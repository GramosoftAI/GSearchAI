"""Structured Records Intelligence Package.

Provides declarative entity profiles, HTML normalization, canonical SHA-256
hashing, deterministic ticket evidence verification, and Phase 0 hybrid
retrieval & orchestration.
"""

from .profile import (
    LifecycleDateColumns,
    StatusDefinition,
    StructuredEntityProfile,
    default_ticket_profile,
)
from .html_normalizer import (
    HTMLNormalizer,
    RecordHashes,
    calculate_source_checksum,
    compute_record_hashes,
    normalize_for_json,
)
from .verifier import (
    DocumentEvidence,
    EffectiveTicketState,
    EvidenceSet,
    FreshnessStatus,
    ResolutionQuality,
    TicketEvidence,
    TicketEvidenceVerifier,
)

__all__ = [
    "LifecycleDateColumns",
    "StatusDefinition",
    "StructuredEntityProfile",
    "default_ticket_profile",
    "HTMLNormalizer",
    "RecordHashes",
    "calculate_source_checksum",
    "compute_record_hashes",
    "normalize_for_json",
    "DocumentEvidence",
    "EffectiveTicketState",
    "EvidenceSet",
    "FreshnessStatus",
    "ResolutionQuality",
    "TicketEvidence",
    "TicketEvidenceVerifier",
]
