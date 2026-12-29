"""Phase 3A: Production Observability & Audit Logging Package

Provides stage-by-stage tracing, diagnostic telemetry, structured audit logging,
anti-leakage parameter sanitization, and production operational metrics.
"""

from .audit_model import DatabaseQueryAuditLog
from .logger import AuditEventNames, DatabaseAuditLogger
from .metrics import DatabaseKnowledgebaseMetrics
from .models import (
    ExecutionTrace,
    PipelineTrace,
    PlanningTrace,
    RetrievalTrace,
    SQLGenerationTrace,
    SynthesisTrace,
)
from .sanitizer import AuditSanitizer
from .tracer import PipelineTracer
from .writer import AuditWriter
from .retention import AuditLogRetentionManager
from .langfuse_bridge import (
    DBObservationHandle,
    dbkb_stage_span,
    dbkb_workflow_trace,
    safe_stage_update,
    sanitize_db_error,
    sanitize_db_query,
    sanitize_db_result_summary,
    sanitize_db_sql_summary,
)

__all__ = [
    "RetrievalTrace",
    "PlanningTrace",
    "SQLGenerationTrace",
    "ExecutionTrace",
    "SynthesisTrace",
    "PipelineTrace",
    "PipelineTracer",
    "DatabaseQueryAuditLog",
    "AuditSanitizer",
    "AuditEventNames",
    "DatabaseAuditLogger",
    "DatabaseKnowledgebaseMetrics",
    "AuditWriter",
    "AuditLogRetentionManager",
    "DBObservationHandle",
    "dbkb_stage_span",
    "dbkb_workflow_trace",
    "safe_stage_update",
    "sanitize_db_error",
    "sanitize_db_query",
    "sanitize_db_result_summary",
    "sanitize_db_sql_summary",
]
