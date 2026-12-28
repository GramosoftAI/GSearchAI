"""Page-level diagnostic PDF extractor (pdfplumber + selective Docling + OCR)."""

import asyncio
import io
import logging
from typing import List, Optional

from ..config import InstantPDFConfig, get_instant_pdf_config
from .base import (
    ExtractedDocument,
    ExtractedPage,
    ExtractedTableData,
    PageDiagnostics,
)
from .docling_engine import DoclingEngine
from .ocr_engine import OCREngine

logger = logging.getLogger(__name__)


def _format_table_markdown(rows: List[List[Optional[str]]]) -> tuple[List[str], List[List[str]], str]:
    cleaned_rows: List[List[str]] = []
    for row in rows:
        cleaned_rows.append([str(cell).replace("\n", " ").strip() if cell is not None else "" for cell in row])
    if not cleaned_rows:
        return [], [], ""

    width = max(len(r) for r in cleaned_rows)
    normalized = [r + [""] * (width - len(r)) for r in cleaned_rows]
    headers = normalized[0]
    body = normalized[1:] if len(normalized) > 1 else []

    lines = [
        "| " + " | ".join(headers) + " |",
        "| " + " | ".join(["---"] * width) + " |",
    ]
    for r in body:
        lines.append("| " + " | ".join(r) + " |")
    return headers, body, "\n".join(lines)


def _compute_garbled_ratio(text: str) -> float:
    if not text:
        return 0.0
    bad = sum(1 for ch in text if ch == "\ufffd" or (ord(ch) < 32 and ch not in "\n\r\t"))
    return bad / max(1, len(text))


def _tables_look_well_formed(tables: List[ExtractedTableData]) -> bool:
    """Return True if pdfplumber extracted multi-column tables with actual cell content."""
    if not tables:
        return True
    for tbl in tables:
        if len(tbl.headers) <= 1:
            return False
        non_empty = sum(1 for h in tbl.headers if h) + sum(1 for r in tbl.rows for c in r if c)
        if non_empty == 0:
            return False
    return True


class PDFExtractionEngine:
    """
    Extracts text, tables, and page diagnostics per page:
    - Clean digital pages remain on fast pdfplumber.
    - Pages with tables or layout anomalies escalate to Docling (digital).
    - Pages with low text density / high image coverage / garbled glyphs escalate to OCREngine.
    """

    def __init__(self, config: Optional[InstantPDFConfig] = None):
        self.config = config or get_instant_pdf_config()
        self.ocr_engine = OCREngine(self.config)

    def _extract_digital_pages_sync(self, pdf_bytes: bytes) -> List[ExtractedPage]:
        import pdfplumber

        pages: List[ExtractedPage] = []
        with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
            for idx, page in enumerate(pdf.pages, start=1):
                raw_text = (page.extract_text(layout=False) or "").strip()
                char_count = len(raw_text)
                area = max(1.0, float((page.width or 1.0) * (page.height or 1.0)))
                text_density = char_count / area

                # Estimate image coverage
                img_area = 0.0
                for img in getattr(page, "images", []) or []:
                    w = float(img.get("width") or 0.0)
                    h = float(img.get("height") or 0.0)
                    img_area += max(0.0, w * h)
                image_coverage = min(1.0, img_area / area)

                # Extract tables via pdfplumber
                raw_tables = page.extract_tables() or []
                extracted_tables: List[ExtractedTableData] = []
                for t_idx, raw_tbl in enumerate(raw_tables):
                    if not raw_tbl:
                        continue
                    headers, body, md_tbl = _format_table_markdown(raw_tbl)
                    if md_tbl:
                        extracted_tables.append(
                            ExtractedTableData(
                                page_number=idx,
                                table_index=t_idx,
                                headers=headers,
                                rows=body,
                                markdown=md_tbl,
                            )
                        )

                garbled = _compute_garbled_ratio(raw_text)
                needs_ocr = (
                    char_count < self.config.min_digital_chars_per_page
                    or garbled > self.config.max_garbled_char_ratio
                    or (image_coverage > self.config.max_image_coverage_for_digital and char_count < 120)
                )
                needs_docling = (not needs_ocr) and (len(extracted_tables) > 0) and (not _tables_look_well_formed(extracted_tables))

                confidence = 1.0
                if needs_ocr:
                    confidence = 0.2
                elif needs_docling:
                    confidence = 0.75

                diag = PageDiagnostics(
                    page_number=idx,
                    char_count=char_count,
                    text_density=round(text_density, 5),
                    image_coverage_ratio=round(image_coverage, 3),
                    table_detected=len(extracted_tables) > 0,
                    garbled_ratio=round(garbled, 4),
                    extraction_confidence=confidence,
                    needs_docling=needs_docling,
                    needs_ocr=needs_ocr,
                )

                combined_md = raw_text
                if extracted_tables:
                    tables_block = "\n\n".join(t.markdown for t in extracted_tables)
                    combined_md = f"{raw_text}\n\n{tables_block}".strip() if raw_text else tables_block

                pages.append(
                    ExtractedPage(
                        page_number=idx,
                        text=raw_text,
                        markdown=combined_md,
                        diagnostics=diag,
                        tables=extracted_tables,
                        extraction_method="pdfplumber",
                        used_ocr=False,
                    )
                )
        return pages

    async def extract(
        self,
        file_bytes: bytes,
        filename: str,
        *,
        privacy_context=None,
    ) -> ExtractedDocument:
        pages = await asyncio.to_thread(self._extract_digital_pages_sync, file_bytes)
        ocr_pages: List[int] = []
        warnings: List[str] = []

        for p in pages:
            if p.diagnostics.needs_ocr:
                ocr_md, method = await self.ocr_engine.ocr_page(
                    pdf_bytes=file_bytes,
                    page_number=p.page_number,
                    filename=filename,
                    privacy_context=privacy_context,
                )
                if ocr_md and len(ocr_md) > len(p.markdown):
                    p.markdown = ocr_md
                    p.text = ocr_md
                    p.extraction_method = method
                    p.used_ocr = True
                    p.diagnostics.extraction_confidence = 0.85
                    ocr_pages.append(p.page_number)
                elif not p.markdown:
                    warnings.append(f"Page {p.page_number} yielded minimal text even after OCR.")
            elif p.diagnostics.needs_docling:
                docling_md, ok = await asyncio.to_thread(
                    DoclingEngine.convert_page_sync,
                    file_bytes,
                    p.page_number,
                    filename,
                    False,
                )
                if ok and len(docling_md) >= max(20, int(len(p.text) * 0.7)):
                    p.markdown = docling_md
                    p.extraction_method = "docling_digital"
                    p.diagnostics.extraction_confidence = 0.95

        return ExtractedDocument(
            filename=filename,
            page_count=len(pages),
            pages=pages,
            ocr_pages=ocr_pages,
            warnings=warnings,
        )
