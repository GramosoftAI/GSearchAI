"""API Request & Response Schemas for Database Knowledgebase

CRITICAL SECURITY RULE:
No API response will ever contain plain or encrypted database passwords.
Credentials are accepted on creation/update, encrypted immediately, and masked in all output.
"""

from pydantic import BaseModel, Field, ConfigDict
from typing import Optional, List, Dict, Any
from datetime import datetime
import uuid

from .connection import DatabaseConnectionConfig, ConnectionTestResult
from .canonical import DatabaseSchema


class DatabaseKnowledgebaseCreate(BaseModel):
    """Payload to create a new database knowledgebase."""
    model_config = ConfigDict(extra="forbid")

    name: str = Field(..., min_length=1, max_length=255, description="Human-readable knowledgebase name")
    description: Optional[str] = Field(default=None, max_length=1000, description="Optional description")
    agent_id: Optional[uuid.UUID] = Field(default=None, description="Optional agent to associate this KB with")
    connection: DatabaseConnectionConfig = Field(..., description="Database connection parameters (passwords are encrypted immediately)")


class DatabaseKnowledgebaseUpdate(BaseModel):
    """Payload to update database knowledgebase metadata or credentials."""
    model_config = ConfigDict(extra="forbid")

    name: Optional[str] = Field(default=None, min_length=1, max_length=255)
    description: Optional[str] = Field(default=None, max_length=1000)
    agent_id: Optional[uuid.UUID] = Field(default=None)
    connection: Optional[DatabaseConnectionConfig] = Field(default=None, description="Updated connection parameters")


class DatabaseKnowledgebaseResponse(BaseModel):
    """
    Public response representation of a DatabaseKnowledgebase.
    NEVER leaks credentials, password hashes, or encrypted payload.
    """
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    tenant_id: uuid.UUID
    user_id: uuid.UUID
    agent_id: Optional[uuid.UUID] = None
    name: str
    description: Optional[str] = None
    database_type: str
    status: str
    schema_version: Optional[str] = None
    masked_dsn: Optional[str] = None
    last_tested_at: Optional[datetime] = None
    last_introspected_at: Optional[datetime] = None
    last_error: Optional[str] = None
    is_active: bool
    created_at: datetime
    updated_at: datetime


class DatabaseKnowledgebaseListResponse(BaseModel):
    """Paginated or listed response of database knowledgebases."""
    success: bool = True
    data: List[DatabaseKnowledgebaseResponse]
    meta: Dict[str, Any] = Field(default_factory=dict)


class DatabaseSchemaResponse(BaseModel):
    """Response containing canonical schema metadata."""
    success: bool = True
    db_knowledgebase_id: uuid.UUID
    schema_version: str
    schema_data: DatabaseSchema
    introspected_at: datetime
    semantic_profile_status: Optional[str] = None


class SchemaSnapshotResponse(BaseModel):
    """Summary of a saved schema snapshot."""
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    db_knowledgebase_id: uuid.UUID
    schema_version: str
    table_count: int
    column_count: int
    relationship_count: int
    created_at: datetime
    semantic_profile_status: Optional[str] = None


class SchemaRetrievalApiRequest(BaseModel):
    """Payload to perform semantic schema retrieval for a user query."""
    model_config = ConfigDict(extra="forbid")

    query: str = Field(..., min_length=1, max_length=2000, description="Natural language question")
    conversation_context: Optional[List[str]] = Field(default=None, description="Optional conversation context")
    top_k_tables: int = Field(default=5, ge=1, le=50, description="Maximum tables to retrieve")
    top_k_columns_per_table: int = Field(default=25, ge=1, le=100, description="Max columns per table")
    include_relationships: bool = Field(default=True, description="Whether to include foreign key join paths")


class QueryPlanApiRequest(BaseModel):
    """Payload to construct a QueryPlanIR for a user query."""
    model_config = ConfigDict(extra="forbid")

    query: str = Field(..., min_length=1, max_length=2000, description="Natural language question")
    top_k_tables: int = Field(default=5, ge=1, le=50, description="Maximum tables to plan")
    top_k_columns_per_table: int = Field(default=25, ge=1, le=100, description="Max columns per table")


class GenerateSQLApiRequest(BaseModel):
    """Payload to generate, validate, and repair candidate SQL."""
    model_config = ConfigDict(extra="forbid")

    query: str = Field(..., min_length=1, max_length=2000, description="Natural language question")
    top_k_tables: int = Field(default=5, ge=1, le=50, description="Maximum tables to include")
    top_k_columns_per_table: int = Field(default=25, ge=1, le=100, description="Max columns per table")
    use_llm: bool = Field(default=True, description="Whether to use LLM or deterministic fallback")


class DatabaseQueryApiRequest(BaseModel):
    """Payload to execute safe, end-to-end natural-language database query."""
    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    query: str = Field(..., min_length=1, max_length=2000, description="Natural language question")
    top_k_tables: int = Field(default=8, ge=1, le=50, description="Maximum tables to include in sub-schema")
    top_k_columns_per_table: int = Field(default=25, ge=1, le=100, description="Maximum columns per table")
    use_llm: bool = Field(default=True, description="Whether to use LLM for candidate SQL generation")
    timeout_seconds: Optional[int] = Field(default=5, ge=1, le=60, description="Execution timeout budget in seconds")
    resolved_entities: Optional[List[Dict[str, Any]]] = Field(default=None, description="Pre-resolved entities to bypass extraction/collision checks")
    selected_tables: Optional[List[str]] = Field(default=None, alias="selectedTables", description="Explicit user-selected tables to target directly")
    execution_strategy: Optional[str] = Field(default=None, alias="executionStrategy", description="Strategy when querying multiple tables: 'separate' | 'union'")
    include_visualization: Optional[bool] = Field(
        default=None,
        alias="includeVisualization",
        description="Optional per-request override to enable/disable chart visualization generation",
    )
    row_limit: Optional[Any] = Field(
        default=None,
        alias="rowLimit",
        description="Optional row limit override: positive integer (1-10000, default 50) or 'ALL' for all rows (capped at safety max 10000).",
    )
    session_id: Optional[uuid.UUID] = Field(
        default=None,
        alias="sessionId",
        description="Optional database chat session ID to inject recent conversation turns for follow-up queries",
    )
    conversation_history: Optional[List[Dict[str, Any]]] = Field(
        default=None,
        alias="conversationHistory",
        description="Optional explicit recent conversation turns for multi-turn follow-up resolution",
    )




class StandardApiResponse(BaseModel):
    """Standard generic API response."""
    success: bool = True
    data: Optional[Any] = None
    error: Optional[str] = None
    meta: Dict[str, Any] = Field(default_factory=dict)


class GlossaryConfirmApiRequest(BaseModel):
    """Payload for operator confirmation and publication of a glossary entry."""
    model_config = ConfigDict(extra="forbid")

    table_name: str = Field(..., min_length=1, max_length=255)
    column_name: str = Field(..., min_length=1, max_length=255)
    synonyms: Optional[List[str]] = Field(default=None)
    business_description: Optional[str] = Field(default=None, max_length=1000)
    semantic_role: Optional[str] = Field(default=None, max_length=100)


class UserMappingItem(BaseModel):
    """Single relationship mapping from frontend ER diagram viewer."""
    model_config = ConfigDict(extra="ignore")

    sourceTable: str = Field(..., alias="sourceTable")
    sourceColumn: str = Field(..., alias="sourceColumn")
    targetTable: str = Field(..., alias="targetTable")
    targetColumn: str = Field(..., alias="targetColumn")
    relationshipType: str = Field(default="many_to_one", alias="relationshipType")
    description: Optional[str] = Field(default=None)
    metadata: Optional[Dict[str, Any]] = Field(default_factory=dict)


class UserMappingBatchRequest(BaseModel):
    """Batch user mapping update payload."""
    model_config = ConfigDict(extra="ignore")

    mappings: List[UserMappingItem] = Field(default_factory=list)


class TableAliasItem(BaseModel):
    """Single table alias definition."""
    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    table_name: str = Field(..., alias="tableName")
    aliases: List[str] = Field(default_factory=list)
    description: Optional[str] = Field(default=None)


class TableAliasSaveRequest(BaseModel):
    """Save table aliases payload (supports single table or batch dictionary/list)."""
    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    table_name: Optional[str] = Field(default=None, alias="tableName")
    aliases: Optional[List[str]] = Field(default=None)
    table_aliases: Optional[Dict[str, List[str]]] = Field(default=None, alias="tableAliases")
    items: Optional[List[TableAliasItem]] = Field(default=None)
    description: Optional[str] = Field(default=None)


class TableAliasResponse(BaseModel):
    """Response containing table aliases mapping."""
    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    success: bool = True
    table_aliases: Dict[str, List[str]] = Field(default_factory=dict)
    message: Optional[str] = None


class ColumnAliasItem(BaseModel):
    """Single column alias entry."""
    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    table_name: str = Field(..., alias="tableName")
    column_name: str = Field(..., alias="columnName")
    aliases: List[str] = Field(default_factory=list)
    description: Optional[str] = Field(default=None)


class ColumnAliasSaveRequest(BaseModel):
    """Save column aliases payload (supports single column or nested/batch dict)."""
    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    table_name: Optional[str] = Field(default=None, alias="tableName")
    column_name: Optional[str] = Field(default=None, alias="columnName")
    aliases: Optional[List[str]] = Field(default=None)
    column_aliases: Optional[Dict[str, Dict[str, List[str]]]] = Field(default=None, alias="columnAliases")
    items: Optional[List[ColumnAliasItem]] = Field(default=None)
    description: Optional[str] = Field(default=None)


class ColumnAliasResponse(BaseModel):
    """Response containing column aliases mapping: { [tableName]: { [columnName]: [alias1, ...] } }."""
    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    success: bool = True
    column_aliases: Dict[str, Dict[str, List[str]]] = Field(default_factory=dict)
    message: Optional[str] = None


class ValueAliasConfirmRequest(BaseModel):
    """Payload to confirm/save a learned column filter value alias for a KB."""
    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    table_name: str = Field(..., min_length=1, max_length=255, alias="tableName")
    column_name: str = Field(..., min_length=1, max_length=255, alias="columnName")
    user_term: str = Field(..., min_length=1, max_length=255, alias="userTerm")
    resolved_value: str = Field(..., min_length=1, max_length=1000, alias="resolvedValue")
    source: str = Field(default="user_disambiguation", max_length=50)


class ValueAliasListResponse(BaseModel):
    """Response listing learned column value aliases for a KB."""
    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    success: bool = True
    value_aliases: List[Dict[str, Any]] = Field(default_factory=list)
    total: int = 0


class StatusMappingUpdateRequest(BaseModel):
    """Update status-code mapping for a configured entity profile and recompute local mirror states."""
    model_config = ConfigDict(extra="forbid")

    schema_name: str = Field(default="public")
    status_mapping_version: str = Field(..., min_length=1, max_length=64)
    status_mapping: Dict[str, Dict[str, Any]] = Field(default_factory=dict)


class StructuredProfileResponse(BaseModel):
    """Response wrapper for structured entity profiles."""
    success: bool = True
    db_knowledgebase_id: uuid.UUID
    profiles: List[Dict[str, Any]] = Field(default_factory=list)


class RecordSyncTriggerRequest(BaseModel):
    """Payload to trigger initial, incremental, or snapshot reconciliation sync."""
    model_config = ConfigDict(extra="forbid")

    mode: str = Field(default="incremental", pattern="^(initial|incremental|reconcile)$")
    schema_name: Optional[str] = Field(default=None)
    table_name: Optional[str] = Field(default=None)
    run_inline: bool = Field(default=True, description="Run inline immediately or enqueue onto ARQ worker")


class DuckDBTableLoadRequest(BaseModel):
    """Payload to extract a full source table and load into an agent-exclusive DuckDB store."""
    model_config = ConfigDict(extra="forbid")

    agent_id: uuid.UUID = Field(..., description="Target AI agent that owns this DuckDB table exclusively")
    schema_name: str = Field(default="public", min_length=1, max_length=128)
    table_name: str = Field(..., min_length=1, max_length=255)
    sync_enabled: bool = Field(default=False, description="Optional periodic sync toggle (default False)")


class DuckDBSyncConfigRequest(BaseModel):
    """Toggle optional incremental synchronization for a DuckDB table."""
    model_config = ConfigDict(extra="forbid")

    sync_enabled: bool


# ============= SECTION 1: COLUMN MAPPING, METRICS, APPROVED JOINS =============

class ColumnMappingSaveItem(BaseModel):
    """Single column mapping entry (business name, description, synonyms, status)."""
    model_config = ConfigDict(extra="ignore")

    table_name: str = Field(..., min_length=1, max_length=255)
    column_name: str = Field(..., min_length=1, max_length=255)
    business_name: Optional[str] = Field(default=None, max_length=255)
    description: Optional[str] = Field(default=None, max_length=2000)
    synonyms: List[str] = Field(default_factory=list)
    status: str = Field(default="verified")  # verified | ai_draft | needs_review
    is_masked: Optional[bool] = Field(
        default=None,
        description="Optional per-user, per-KB LLM masking toggle for this column",
    )


class ColumnMappingBatchSaveRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    items: List[ColumnMappingSaveItem] = Field(default_factory=list)


class ColumnMaskingItem(BaseModel):
    """Single column masking toggle entry."""
    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    table_name: str = Field(..., min_length=1, max_length=255, alias="tableName")
    column_name: str = Field(..., min_length=1, max_length=255, alias="columnName")
    is_masked: bool = Field(default=False, alias="isMasked")


class ColumnMaskingUpdateRequest(BaseModel):
    """Update per-user, per-KB column masking settings (single item or batch)."""
    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    table_name: Optional[str] = Field(default=None, max_length=255, alias="tableName")
    column_name: Optional[str] = Field(default=None, max_length=255, alias="columnName")
    is_masked: Optional[bool] = Field(default=None, alias="isMasked")
    items: Optional[List[ColumnMaskingItem]] = Field(default=None)


class ColumnMaskingResponse(BaseModel):
    """Response listing per-user, per-KB column masking configuration."""
    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    success: bool = True
    db_knowledgebase_id: uuid.UUID
    user_id: Optional[uuid.UUID] = None
    items: List[ColumnMaskingItem] = Field(default_factory=list)
    masking_map: Dict[str, Dict[str, bool]] = Field(default_factory=dict)
    masked_count: int = 0


class ColumnMappingDraftRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    table_name: Optional[str] = None
    overwrite_verified: bool = False


class ColumnMappingVerifyRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    table_name: Optional[str] = None
    column_names: Optional[List[str]] = None


class ResolvePhraseRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    phrase: str = Field(..., min_length=1, max_length=500)
    table_name: Optional[str] = None
    limit: int = Field(default=5, ge=1, le=20)


class SemanticMetricRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: Optional[str] = None
    name: str = Field(..., min_length=1, max_length=255)
    description: Optional[str] = Field(default=None, max_length=2000)
    formula_sql: str = Field(..., min_length=1, max_length=2000)
    table_name: Optional[str] = Field(default=None, max_length=255)
    depends_on_columns: List[str] = Field(default_factory=list)
    filter_condition: Optional[str] = Field(default=None, max_length=1000)
    synonyms: List[str] = Field(default_factory=list)
    unit: Optional[str] = Field(default=None, max_length=64)
    status: str = Field(default="verified")


class ApprovedJoinRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    source_table: str = Field(..., min_length=1, max_length=255)
    source_column: str = Field(..., min_length=1, max_length=255)
    target_table: str = Field(..., min_length=1, max_length=255)
    target_column: str = Field(..., min_length=1, max_length=255)
    relationship_type: str = Field(default="many_to_one", max_length=50)
    description: Optional[str] = Field(default=None, max_length=1000)
    status: str = Field(default="approved")  # approved | rejected | suggested
    source: str = Field(default="user")


class UnmatchedTermResolveRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    table_name: Optional[str] = None
    column_name: Optional[str] = None
    action: str = Field(default="map")  # map | ignore


# ============= PHASE 2: VALUE MAPPING & CONFIGURATION =============

class ValueMappingEntry(BaseModel):
    model_config = ConfigDict(extra="ignore")

    raw_value: str
    meaning: Optional[str] = None
    synonyms: List[str] = Field(default_factory=list)
    status: str = Field(default="verified")


class ValueMappingSaveRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    table_name: str = Field(..., min_length=1, max_length=255)
    column_name: str = Field(..., min_length=1, max_length=255)
    value_matching_method: str = Field(default="auto")  # auto | value_index | live_lookup | identifier | code_mapping
    auto_apply_threshold: float = Field(default=0.85, ge=0.0, le=1.0)
    ask_user_min_threshold: float = Field(default=0.50, ge=0.0, le=1.0)
    values: List[ValueMappingEntry] = Field(default_factory=list)


class ValueMappingDraftRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    table_name: str = Field(..., min_length=1, max_length=255)
    column_name: str = Field(..., min_length=1, max_length=255)






