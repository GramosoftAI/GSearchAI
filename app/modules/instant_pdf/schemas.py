"""Pydantic schemas and internal DTOs for Instant PDF Intelligence."""

from enum import Enum
from typing import Any, Dict, List, Optional
from pydantic import BaseModel, Field


class DocumentStatus(str, Enum):
    QUEUED = "queued"
    VALIDATING = "validating"
    EXTRACTING = "extracting"
    ANALYZING = "analyzing"
    INDEXING = "indexing"
    READY = "ready"
    FAILED = "failed"
    CANCELLED = "cancelled"


class UploadPDFResponse(BaseModel):
    doc_id: str
    session_id: str
    agent_id: str = "default"
    filename: str
    status: DocumentStatus
    page_count: int = 0
    file_size_bytes: int = 0
    deduplicated: bool = False
    message: str = "PDF accepted for instant processing."


class DocumentStatusResponse(BaseModel):
    doc_id: str
    session_id: str
    agent_id: str = "default"
    filename: str
    status: DocumentStatus
    progress_pct: int = Field(default=0, ge=0, le=100)
    page_count: int = 0
    ocr_pages: List[int] = Field(default_factory=list)
    table_count: int = 0
    chunk_count: int = 0
    error: Optional[str] = None
    created_at: float
    expires_at: float


class SessionDocumentItem(BaseModel):
    doc_id: str
    agent_id: str = "default"
    filename: str
    status: DocumentStatus
    progress_pct: int
    page_count: int
    file_size_bytes: int
    expires_at: float


class SessionDocumentsResponse(BaseModel):
    session_id: str
    documents: List[SessionDocumentItem] = Field(default_factory=list)


class AgentDocumentsResponse(BaseModel):
    agent_id: str
    documents: List[SessionDocumentItem] = Field(default_factory=list)


class DeleteDocumentResponse(BaseModel):
    doc_id: str
    deleted: bool
    message: str


class EphemeralCitation(BaseModel):
    doc_id: str
    filename: str
    page: int
    snippet: str
    score: float
    chunk_id: str
    section: Optional[str] = None
    ephemeral: bool = True

    def to_ws_source(self) -> Dict[str, Any]:
        """Convert to GSearch WebSocket metadata source format compatible with Source Citation UI."""
        return {
            "chunk_id": self.chunk_id,
            "doc_id": self.doc_id,
            "kb_id": self.doc_id,
            "source": self.filename,
            "filename": self.filename,
            "page": self.page,
            "page_number": self.page,
            "score": round(self.score, 4),
            "snippet": self.snippet,
            "content": self.snippet,
            "section": self.section,
            "reason": "EPHEMERAL_PDF_HYBRID",
            "ephemeral": True,
        }


class EphemeralQARequest(BaseModel):
    query: str = Field(..., min_length=1, max_length=4000)
    session_id: str
    doc_ids: Optional[List[str]] = None
    strict_ephemeral_chat: Optional[bool] = None
