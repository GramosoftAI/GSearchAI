"""Base extractor protocols and structured page/document models."""

from dataclasses import dataclass, field
from typing import List, Optional, Protocol


@dataclass
class PageDiagnostics:
    page_number: int
    char_count: int = 0
    text_density: float = 0.0
    image_coverage_ratio: float = 0.0
    table_detected: bool = False
    garbled_ratio: float = 0.0
    extraction_confidence: float = 1.0
    needs_docling: bool = False
    needs_ocr: bool = False


@dataclass
class ExtractedTableData:
    page_number: int
    table_index: int
    headers: List[str]
    rows: List[List[str]]
    markdown: str


@dataclass
class ExtractedPage:
    page_number: int
    text: str
    markdown: str
    diagnostics: PageDiagnostics
    tables: List[ExtractedTableData] = field(default_factory=list)
    extraction_method: str = "pdfplumber"
    used_ocr: bool = False


@dataclass
class ExtractedDocument:
    filename: str
    page_count: int
    pages: List[ExtractedPage]
    ocr_pages: List[int] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)


class BaseDocumentExtractor(Protocol):
    """Extensible extractor contract (PDF today; DOCX/XLSX in future)."""

    async def extract(self, file_bytes: bytes, filename: str) -> ExtractedDocument: ...
