"""Data models and lifecycle state for ephemeral PDF contexts."""

from dataclasses import dataclass, field
import time
from typing import Any, Dict, List, Optional

from ..schemas import DocumentStatus


@dataclass
class EphemeralTable:
    page_number: int
    table_index: int
    headers: List[str]
    markdown: str
    row_count: int


@dataclass
class EphemeralChunk:
    chunk_id: str
    doc_id: str
    filename: str
    page_number: int
    chunk_index: int
    content: str
    section: Optional[str] = None
    is_table: bool = False
    tokens: List[str] = field(default_factory=list)
    embedding: Optional[List[float]] = None


@dataclass
class EphemeralDocumentContext:
    doc_id: str
    tenant_id: str
    user_id: str
    session_id: str
    filename: str
    file_size_bytes: int
    page_count: int
    agent_id: str = "default"
    file_hash: str = ""
    status: DocumentStatus = DocumentStatus.QUEUED
    progress_pct: int = 0
    ocr_pages: List[int] = field(default_factory=list)
    table_count: int = 0
    chunks: List[EphemeralChunk] = field(default_factory=list)
    tables: List[EphemeralTable] = field(default_factory=list)
    has_embeddings: bool = False
    error: Optional[str] = None
    created_at: float = field(default_factory=time.time)
    last_accessed_at: float = field(default_factory=time.time)
    expires_at: float = field(default_factory=lambda: time.time() + 86400)
    active_queries: int = 0
    estimated_bytes: int = 0

    def touch(self, ttl_seconds: int) -> None:
        now = time.time()
        self.last_accessed_at = now
        self.expires_at = now + ttl_seconds

    def is_expired(self, now: Optional[float] = None) -> bool:
        return (now or time.time()) >= self.expires_at

    def recompute_estimated_bytes(self) -> int:
        total = 0
        for c in self.chunks:
            total += len(c.content.encode("utf-8", errors="ignore"))
            if c.embedding:
                total += len(c.embedding) * 4
        self.estimated_bytes = total
        return total

    def to_status_dict(self) -> Dict[str, Any]:
        return {
            "doc_id": self.doc_id,
            "session_id": self.session_id,
            "agent_id": self.agent_id,
            "filename": self.filename,
            "status": self.status,
            "progress_pct": self.progress_pct,
            "page_count": self.page_count,
            "ocr_pages": list(self.ocr_pages),
            "table_count": self.table_count,
            "chunk_count": len(self.chunks),
            "error": self.error,
            "created_at": self.created_at,
            "expires_at": self.expires_at,
        }
