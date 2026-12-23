"""Schema-Driven Profile Resolver for Direct External PostgreSQL Querying.

Discovers table structures, column names, data types, primary/foreign keys,
and estimated row counts directly from the connected PostgreSQL database
(without copying or ingesting table data), and builds validated
StructuredEntityProfile instances for dynamic ticket & generic-table search.
"""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .profile import (
    LifecycleDateColumns,
    StatusDefinition,
    StructuredEntityProfile,
    default_ticket_profile,
    validate_sql_identifier,
)

logger = logging.getLogger(__name__)

_PII_COL_RE = re.compile(
    r"(?:^|_)(?:email|mail|phone|ph_number|mobile|contact_number|cc|password|passwd|secret|token|ssn|aadhaar|pan|entered_by|entered_by2|agent_code|assignee_code)(?:$|_)",
    re.IGNORECASE,
)

_TICKET_TABLE_NAME_HINTS = ("ticket", "incident", "issue", "helpdesk", "support", "case")

_SUBJECT_ALIASES = ("subject", "title", "summary", "short_description", "ticket_subject", "issue_title")
_DESC_ALIASES = ("description_plain_text", "desc_text", "description", "issue_description", "details", "body", "problem_description")
_RES_ALIASES = ("action_taken_resolution", "resolution", "resolution_notes", "solution", "fix", "action_taken", "closing_notes")
_STATUS_ALIASES = ("status_code", "ticket_status", "status", "state")
_BKEY_ALIASES = ("ticket_num", "ticket_code", "ticket_no", "incident_number", "issue_key", "case_number", "code", "num")
_PK_ALIASES = ("id", "ticket_id", "case_id", "issue_id")
_TYPE_ALIASES = ("ticket_type", "record_type", "issue_type", "type")
_CATEGORY_ALIASES = ("category", "sub_category", "sub_sub_category", "subcategory")
_BRANCH_ALIASES = ("branch_code", "branch_name", "branch_location", "branch", "location")
_GROUP_ALIASES = ("group_code", "group_name", "assignment_group", "team")
_PRIORITY_ALIASES = ("priority_code", "priority", "severity")
_COMPANY_ALIASES = ("company_code", "company", "organization", "org_code")
_WATERMARK_ALIASES = ("last_modified_date", "updated_at", "modified_at", "entered_on", "created_at")
_ATTACH_ALIASES = ("attachment_file_paths", "attachments", "attachment_paths")
_SUPPORTING_EXTRA = ("reason_for_onhold_pending", "reason_for_reopen", "reason_code", "tags")


@dataclass
class DiscoveredColumn:
    name: str
    data_type: str = "text"
    udt_name: str = "text"
    is_primary_key: bool = False
    fk_target: Optional[str] = None


@dataclass
class DiscoveredTableSchema:
    schema_name: str
    table_name: str
    columns: List[DiscoveredColumn] = field(default_factory=list)
    estimated_rows: int = 0
    primary_keys: List[str] = field(default_factory=list)
    foreign_keys: Dict[str, str] = field(default_factory=dict)

    @property
    def column_names(self) -> List[str]:
        return [c.name for c in self.columns]

    @property
    def col_lower_map(self) -> Dict[str, str]:
        return {c.name.lower(): c.name for c in self.columns}

    @property
    def qualified_name(self) -> str:
        return f"{self.schema_name}.{self.table_name}"


def _is_pii_column(col_name: str) -> bool:
    return bool(_PII_COL_RE.search(col_name or ""))


def _pick_first_existing(col_map: Dict[str, str], aliases: Sequence[str]) -> Optional[str]:
    for alias in aliases:
        if alias.lower() in col_map:
            return col_map[alias.lower()]
    return None


def _pick_all_existing(col_map: Dict[str, str], aliases: Sequence[str]) -> List[str]:
    out: List[str] = []
    for alias in aliases:
        actual = col_map.get(alias.lower())
        if actual and actual not in out:
            out.append(actual)
    return out


def _score_ticket_table(tbl: DiscoveredTableSchema) -> float:
    """Score how strongly a table resembles a ticketing/support table."""
    cols_low = set(tbl.col_lower_map.keys())
    score = 0.0
    tname = tbl.table_name.lower()
    if tname in ("ticket", "tickets", "support_tickets", "helpdesk_tickets"):
        score += 10.0
    elif any(h in tname for h in _TICKET_TABLE_NAME_HINTS):
        score += 5.0

    for alias in _BKEY_ALIASES[:5]:
        if alias in cols_low:
            score += 4.0
            break
    for alias in _RES_ALIASES[:3]:
        if alias in cols_low:
            score += 5.0
            break
    for alias in _DESC_ALIASES[:4]:
        if alias in cols_low:
            score += 3.0
            break
    for alias in _SUBJECT_ALIASES[:3]:
        if alias in cols_low:
            score += 3.0
            break
    for alias in _STATUS_ALIASES[:3]:
        if alias in cols_low:
            score += 2.0
            break
    if tbl.estimated_rows > 0:
        score += min(2.0, tbl.estimated_rows / 1000.0)
    return score


def _default_status_mapping() -> Dict[str, StatusDefinition]:
    return {
        "GSLSTRES": StatusDefinition(label="Resolved", is_resolved=True, is_provisional=True),
        "RESOLVED": StatusDefinition(label="Resolved", is_resolved=True, is_provisional=False),
        "CLOSED": StatusDefinition(label="Closed", is_resolved=True, is_closed=True, is_provisional=False),
        "GSLSTCLS": StatusDefinition(label="Closed", is_resolved=True, is_closed=True, is_provisional=True),
        "GSLSTIPG": StatusDefinition(label="In Progress", is_in_progress=True, is_provisional=True),
        "IN_PROGRESS": StatusDefinition(label="In Progress", is_in_progress=True, is_provisional=False),
        "GSLSTOPN": StatusDefinition(label="Open", is_open=True, is_provisional=True),
        "OPEN": StatusDefinition(label="Open", is_open=True, is_provisional=False),
    }


def _safe_ident(name: Optional[str]) -> Optional[str]:
    if not name:
        return None
    try:
        return validate_sql_identifier(name)
    except ValueError:
        return None


def build_profile_from_discovered_table(tbl: DiscoveredTableSchema) -> StructuredEntityProfile:
    """Construct a schema-accurate StructuredEntityProfile from an introspected table."""
    col_map = tbl.col_lower_map
    non_pii_cols = [c.name for c in tbl.columns if not _is_pii_column(c.name) and _safe_ident(c.name)]
    pii_cols = [c.name for c in tbl.columns if _is_pii_column(c.name) and _safe_ident(c.name)]

    pk = (
        next((c for c in tbl.primary_keys if c.lower() in col_map), None)
        or _pick_first_existing(col_map, _PK_ALIASES)
        or (non_pii_cols[0] if non_pii_cols else tbl.columns[0].name)
    )
    bkey = _pick_first_existing(col_map, _BKEY_ALIASES) or pk
    subj = _pick_first_existing(col_map, _SUBJECT_ALIASES) or bkey
    title_col = _pick_first_existing(col_map, ("title",))
    if title_col == subj:
        title_col = None

    desc_cols = _pick_all_existing(col_map, _DESC_ALIASES)
    res_cols = _pick_all_existing(col_map, _RES_ALIASES)
    status_col = _pick_first_existing(col_map, _STATUS_ALIASES) or pk
    rec_type_col = _pick_first_existing(col_map, _TYPE_ALIASES)
    cat_cols = _pick_all_existing(col_map, _CATEGORY_ALIASES)
    branch_cols = _pick_all_existing(col_map, _BRANCH_ALIASES)
    group_col = _pick_first_existing(col_map, _GROUP_ALIASES)
    priority_col = _pick_first_existing(col_map, _PRIORITY_ALIASES)
    company_col = _pick_first_existing(col_map, _COMPANY_ALIASES)
    watermark_cols = _pick_all_existing(col_map, _WATERMARK_ALIASES)
    attach_cols = _pick_all_existing(col_map, _ATTACH_ALIASES)
    html_cols = [c for c in ("description", "desc_html", "body_html") if c in col_map]
    html_cols = [col_map[c] for c in html_cols]

    # Lifecycle dates — only include columns that actually exist
    lc_created = _pick_first_existing(col_map, ("entered_on", "created_at", "created_date")) or watermark_cols[0] if watermark_cols else pk
    lc_modified = _pick_first_existing(col_map, ("last_modified_date", "updated_at", "modified_at")) or lc_created
    lifecycle = LifecycleDateColumns(
        created_at=lc_created,
        modified_at=lc_modified,
        resolved_at=_pick_first_existing(col_map, ("resolve_date", "resolved_at", "resolution_date")),
        closed_at=_pick_first_existing(col_map, ("close_date", "closed_at")),
        reopened_at=_pick_first_existing(col_map, ("reopen_date", "reopened_at")),
        second_resolved_at=_pick_first_existing(col_map, ("second_resolve_date", "second_resolved_at")),
    )

    is_ticket_table = bool(desc_cols or res_cols or _pick_first_existing(col_map, _SUBJECT_ALIASES))
    # Keep filter_allowlist_columns strictly to existing non-PII columns
    allowlist_candidates = (
        _pick_all_existing(col_map, _SUPPORTING_EXTRA)
        + ([c for c in non_pii_cols[:40]] if not is_ticket_table else [c for c in non_pii_cols if c not in {pk, bkey, subj}])
    )
    dedup_allowlist: List[str] = []
    seen_low = set()
    for c in allowlist_candidates:
        if c.lower() not in seen_low and _safe_ident(c):
            seen_low.add(c.lower())
            dedup_allowlist.append(c)

    pk_col_obj = next((c for c in tbl.columns if c.name.lower() == pk.lower()), None)
    pk_cast = "text"
    if pk_col_obj:
        dt = pk_col_obj.udt_name.lower()
        if "uuid" in dt:
            pk_cast = "uuid"
        elif dt in ("int8", "int4", "bigint", "integer"):
            pk_cast = "bigint"

    return StructuredEntityProfile(
        schema_name=tbl.schema_name,
        table_name=tbl.table_name,
        entity_type="support_ticket" if is_ticket_table else "generic_table",
        primary_key=pk,
        primary_key_cast=pk_cast,
        business_key=bkey,
        watermark_ts_columns=watermark_cols,
        html_columns=html_cols,
        subject_column=subj,
        title_column=title_col,
        description_columns=desc_cols,
        resolution_columns=res_cols,
        status_column=status_col,
        record_type_column=rec_type_col,
        category_columns=cat_cols,
        branch_columns=branch_cols,
        group_column=group_col,
        priority_column=priority_col,
        company_column=company_col,
        lifecycle_date_columns=lifecycle,
        filter_allowlist_columns=dedup_allowlist,
        pii_blocked_columns=pii_cols,
        attachment_metadata_columns=attach_cols,
        status_mapping_version="v1-provisional",
        status_mapping=_default_status_mapping(),
        normalization_version="v1",
    )


def intersect_profile_with_schema(
    profile: StructuredEntityProfile,
    tbl: DiscoveredTableSchema,
) -> StructuredEntityProfile:
    """Validate a configured profile against actual DB columns so SELECT never references missing columns."""
    col_map = tbl.col_lower_map

    def _keep_existing(cols: Sequence[str]) -> List[str]:
        return [col_map[c.lower()] for c in cols if c and c.lower() in col_map]

    def _keep_opt(col: Optional[str]) -> Optional[str]:
        return col_map[col.lower()] if col and col.lower() in col_map else None

    updated = profile.model_copy(deep=True)
    if profile.primary_key.lower() in col_map:
        updated.primary_key = col_map[profile.primary_key.lower()]
    if profile.business_key.lower() in col_map:
        updated.business_key = col_map[profile.business_key.lower()]
    if profile.subject_column.lower() in col_map:
        updated.subject_column = col_map[profile.subject_column.lower()]
    updated.title_column = _keep_opt(profile.title_column)
    updated.record_type_column = _keep_opt(profile.record_type_column)
    updated.group_column = _keep_opt(profile.group_column)
    updated.priority_column = _keep_opt(profile.priority_column)
    updated.company_column = _keep_opt(profile.company_column)
    if profile.status_column.lower() in col_map:
        updated.status_column = col_map[profile.status_column.lower()]
    updated.description_columns = _keep_existing(profile.description_columns)
    updated.resolution_columns = _keep_existing(profile.resolution_columns)
    updated.category_columns = _keep_existing(profile.category_columns)
    updated.branch_columns = _keep_existing(profile.branch_columns)
    updated.watermark_ts_columns = _keep_existing(profile.watermark_ts_columns)
    updated.html_columns = _keep_existing(profile.html_columns)
    updated.attachment_metadata_columns = _keep_existing(profile.attachment_metadata_columns)
    updated.filter_allowlist_columns = _keep_existing(profile.filter_allowlist_columns)
    updated.pii_blocked_columns = _keep_existing(profile.pii_blocked_columns)
    return updated


class SchemaDrivenProfileResolver:
    """Caches discovered external PostgreSQL schemas & resolves accurate StructuredEntityProfiles."""

    _cache: Dict[str, Tuple[float, List[DiscoveredTableSchema]]] = {}
    _TTL_SECONDS = 300.0

    @classmethod
    def clear_cache(cls, kb_id: Optional[str] = None) -> None:
        if kb_id is None:
            cls._cache.clear()
        else:
            for k in [k for k in cls._cache if k.startswith(f"{kb_id}:")]:
                cls._cache.pop(k, None)

    @classmethod
    async def discover_tables(
        cls,
        *,
        kb_id: str,
        schema_version: Optional[str],
        adapter: Any,
    ) -> List[DiscoveredTableSchema]:
        cache_key = f"{kb_id}:{schema_version or 'live'}"
        now = time.monotonic()
        cached = cls._cache.get(cache_key)
        if cached and (now - cached[0]) < cls._TTL_SECONDS:
            return cached[1]

        if not hasattr(adapter, "discover_schema_metadata"):
            return []

        raw_tables = await adapter.discover_schema_metadata()
        tables: List[DiscoveredTableSchema] = []
        for rt in raw_tables or []:
            cols = [
                DiscoveredColumn(
                    name=c["name"],
                    data_type=c.get("data_type", "text"),
                    udt_name=c.get("udt_name", "text"),
                    is_primary_key=bool(c.get("is_primary_key")),
                    fk_target=c.get("fk_target"),
                )
                for c in rt.get("columns", [])
                if _safe_ident(c.get("name"))
            ]
            if not cols or not _safe_ident(rt.get("schema_name")) or not _safe_ident(rt.get("table_name")):
                continue
            tables.append(
                DiscoveredTableSchema(
                    schema_name=rt["schema_name"],
                    table_name=rt["table_name"],
                    columns=cols,
                    estimated_rows=int(rt.get("estimated_rows") or 0),
                    primary_keys=list(rt.get("primary_keys") or []),
                    foreign_keys=dict(rt.get("foreign_keys") or {}),
                )
            )
        cls._cache[cache_key] = (now, tables)
        return tables

    @classmethod
    async def resolve_profiles_for_kb(
        cls,
        *,
        kb: Any,
        adapter: Any,
        max_tables: int = 3,
    ) -> List[Tuple[StructuredEntityProfile, Optional[DiscoveredTableSchema]]]:
        """Resolve validated StructuredEntityProfiles directly from the connected PostgreSQL schema."""
        raw_settings = kb.settings if isinstance(getattr(kb, "settings", None), dict) else {}
        configured_raw = raw_settings.get("structured_profiles", [])
        configured_profiles: List[StructuredEntityProfile] = []
        for p in configured_raw:
            try:
                configured_profiles.append(StructuredEntityProfile(**p))
            except Exception as exc:
                logger.debug(f"[SchemaDrivenProfileResolver] Skipping invalid configured profile: {exc}")

        discovered_tables: List[DiscoveredTableSchema] = []
        try:
            discovered_tables = await cls.discover_tables(
                kb_id=str(kb.id),
                schema_version=getattr(kb, "schema_version", None),
                adapter=adapter,
            )
        except Exception as exc:
            logger.debug(f"[SchemaDrivenProfileResolver] Schema discovery failed for KB {kb.id}: {exc}")

        table_by_qname = {t.qualified_name.lower(): t for t in discovered_tables}

        if configured_profiles:
            resolved: List[Tuple[StructuredEntityProfile, Optional[DiscoveredTableSchema]]] = []
            for cp in configured_profiles:
                matched_tbl = table_by_qname.get(f"{cp.schema_name}.{cp.table_name}".lower())
                if matched_tbl is not None:
                    resolved.append((intersect_profile_with_schema(cp, matched_tbl), matched_tbl))
                else:
                    resolved.append((cp, None))
            return resolved

        if discovered_tables:
            ranked = sorted(discovered_tables, key=_score_ticket_table, reverse=True)
            # Prefer ticket-like tables if any score >= 5.0, else take top tables up to max_tables
            ticket_like = [t for t in ranked if _score_ticket_table(t) >= 5.0]
            chosen = (ticket_like or ranked)[:max_tables]
            return [(build_profile_from_discovered_table(t), t) for t in chosen]

        return [(default_ticket_profile(), None)]
