"""Declarative Structured Entity Profile Configuration.

Defines schema-agnostic entity mappings so synchronization, retrieval, and
verification never hardcode table names, primary key names (such as 'id'), or
ticket-specific column assumptions.
"""

import re
from typing import Dict, List, Literal, Optional
from pydantic import BaseModel, Field, field_validator

_SQL_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def validate_sql_identifier(name: str) -> str:
    """Validate and return a safe SQL identifier (prevents SQL injection in dynamic builders)."""
    if not name or not _SQL_IDENT_RE.match(name):
        raise ValueError(f"Unsafe or invalid SQL identifier: {name!r}")
    return name


def quote_sql_identifier(name: str) -> str:
    """Safely double-quote a validated SQL identifier."""
    return f'"{validate_sql_identifier(name)}"'


class StatusDefinition(BaseModel):
    """Client-configured mapping from raw status_code to human-readable semantics."""

    label: str
    is_resolved: bool = False
    is_in_progress: bool = False
    is_open: bool = False
    is_closed: bool = False
    is_provisional: bool = False


class LifecycleDateColumns(BaseModel):
    """Maps generic lifecycle timestamps to table-specific column names."""

    created_at: str = "entered_on"
    modified_at: str = "last_modified_date"
    resolved_at: Optional[str] = "resolve_date"
    closed_at: Optional[str] = "close_date"
    reopened_at: Optional[str] = "reopen_date"
    second_resolved_at: Optional[str] = "second_resolve_date"


class StructuredEntityProfile(BaseModel):
    """Declarative configuration for a structured database table."""

    schema_name: str = "public"
    table_name: str
    entity_type: str = "support_ticket"
    primary_key: str
    primary_key_cast: Literal["text", "uuid", "bigint"] = "text"
    business_key: str
    watermark_ts_columns: List[str] = Field(
        default_factory=lambda: ["last_modified_date", "entered_on"]
    )
    html_columns: List[str] = Field(default_factory=list)
    subject_column: str = "subject"
    title_column: Optional[str] = "title"
    description_columns: List[str] = Field(
        default_factory=lambda: ["desc_text", "description"]
    )
    resolution_columns: List[str] = Field(
        default_factory=lambda: ["action_taken_resolution"]
    )
    status_column: str = "status_code"
    record_type_column: Optional[str] = "ticket_type"
    category_columns: List[str] = Field(
        default_factory=lambda: ["category", "sub_category", "sub_sub_category"]
    )
    branch_columns: List[str] = Field(
        default_factory=lambda: ["branch_code", "branch_name", "branch_location"]
    )
    group_column: Optional[str] = "group_code"
    priority_column: Optional[str] = "priority_code"
    company_column: Optional[str] = "company_code"
    lifecycle_date_columns: LifecycleDateColumns = Field(
        default_factory=LifecycleDateColumns
    )
    filter_allowlist_columns: List[str] = Field(default_factory=list)
    pii_blocked_columns: List[str] = Field(default_factory=list)
    attachment_metadata_columns: List[str] = Field(
        default_factory=lambda: ["attachment_file_paths"]
    )
    status_mapping_version: str = "v1-provisional"
    status_mapping: Dict[str, StatusDefinition] = Field(default_factory=dict)
    normalization_version: str = "v1"

    @field_validator("schema_name", "table_name", "primary_key", "business_key", "status_column")
    @classmethod
    def _validate_core_identifiers(cls, value: str) -> str:
        return validate_sql_identifier(value)

    @field_validator(
        "watermark_ts_columns",
        "html_columns",
        "description_columns",
        "resolution_columns",
        "category_columns",
        "branch_columns",
        "filter_allowlist_columns",
        "pii_blocked_columns",
        "attachment_metadata_columns",
    )
    @classmethod
    def _validate_identifier_lists(cls, values: List[str]) -> List[str]:
        return [validate_sql_identifier(v) for v in values]

    def allowed_non_pii_columns(self) -> List[str]:
        """Return deduplicated allowlisted columns with PII-blocked columns strictly removed."""
        blocked = {c.lower() for c in self.pii_blocked_columns}
        ordered: List[str] = []
        seen = set()
        candidates = (
            [self.primary_key, self.business_key, self.subject_column]
            + ([self.title_column] if self.title_column else [])
            + ([self.record_type_column] if self.record_type_column else [])
            + self.description_columns
            + self.resolution_columns
            + [self.status_column]
            + self.category_columns
            + self.branch_columns
            + ([self.group_column] if self.group_column else [])
            + ([self.priority_column] if self.priority_column else [])
            + ([self.company_column] if self.company_column else [])
            + self.watermark_ts_columns
            + self.attachment_metadata_columns
            + self.filter_allowlist_columns
        )
        for col in candidates:
            low = col.lower()
            if low not in blocked and low not in seen:
                seen.add(low)
                ordered.append(col)
        return ordered

    def qualified_table(self) -> str:
        """Return safely double-quoted schema.table identifier."""
        return f"{quote_sql_identifier(self.schema_name)}.{quote_sql_identifier(self.table_name)}"


def default_ticket_profile(
    *,
    schema_name: str = "public",
    table_name: str = "ticket",
    primary_key: str = "id",
    business_key: str = "ticket_num",
) -> StructuredEntityProfile:
    """Build the default StructuredEntityProfile matching the 72-column ticket schema."""
    return StructuredEntityProfile(
        schema_name=schema_name,
        table_name=table_name,
        entity_type="support_ticket",
        primary_key=primary_key,
        primary_key_cast="text",
        business_key=business_key,
        watermark_ts_columns=["last_modified_date", "entered_on"],
        html_columns=["description"],
        subject_column="subject",
        title_column="title",
        description_columns=["desc_text", "description"],
        resolution_columns=["action_taken_resolution"],
        status_column="status_code",
        record_type_column="ticket_type",
        category_columns=["category", "sub_category", "sub_sub_category"],
        branch_columns=["branch_code", "branch_name", "branch_location"],
        group_column="group_code",
        priority_column="priority_code",
        company_column="company_code",
        lifecycle_date_columns=LifecycleDateColumns(
            created_at="entered_on",
            modified_at="last_modified_date",
            resolved_at="resolve_date",
            closed_at="close_date",
            reopened_at="reopen_date",
            second_resolved_at="second_resolve_date",
        ),
        filter_allowlist_columns=[
            "id",
            "ticket_num",
            "ticket_code",
            "ticket_type",
            "status_code",
            "category",
            "sub_category",
            "sub_sub_category",
            "branch_code",
            "branch_name",
            "branch_location",
            "group_code",
            "priority_code",
            "impact_code",
            "urgency_code",
            "company_code",
            "source_code",
            "tags",
            "is_child",
            "parent_ticket_id",
            "parent_ticket_num",
            "reason_code",
            "reason_for_onhold_pending",
            "reason_for_reopen",
            "resolution_type_code",
            "vendor_code",
            "vendor_case_id",
            "entered_on",
            "last_modified_date",
            "resolve_date",
            "close_date",
            "reopen_date",
            "second_resolve_date",
            "attachment_file_paths",
        ],
        pii_blocked_columns=[
            "sender_email",
            "service_desk_email",
            "cc",
            "user_ph_number",
            "additional_contact_number",
            "contact_code",
            "entered_by",
            "entered_by2",
            "agent_code",
            "assignee_code",
        ],
        attachment_metadata_columns=["attachment_file_paths"],
        status_mapping_version="v1-provisional",
        status_mapping={
            "GSLSTRES": StatusDefinition(
                label="Resolved",
                is_resolved=True,
                is_provisional=True,
            ),
            "GSLSTIPG": StatusDefinition(
                label="In Progress",
                is_in_progress=True,
                is_provisional=True,
            ),
            "GSLSTOPN": StatusDefinition(
                label="Open",
                is_open=True,
                is_provisional=True,
            ),
        },
        normalization_version="v1",
    )
