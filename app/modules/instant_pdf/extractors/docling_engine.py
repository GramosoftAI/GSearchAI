"""Docling in-memory extraction engine using DocumentStream and single-page subsetting."""

import io
import logging
import threading
from typing import List, Optional, Tuple

logger = logging.getLogger(__name__)

_CONVERTER_LOCK = threading.Lock()
_DIGITAL_CONVERTER = None
_OCR_CONVERTER = None


def _get_docling_converter(enable_ocr: bool = False):
    global _DIGITAL_CONVERTER, _OCR_CONVERTER
    if enable_ocr and _OCR_CONVERTER is not None:
        return _OCR_CONVERTER
    if (not enable_ocr) and _DIGITAL_CONVERTER is not None:
        return _DIGITAL_CONVERTER

    with _CONVERTER_LOCK:
        if enable_ocr and _OCR_CONVERTER is not None:
            return _OCR_CONVERTER
        if (not enable_ocr) and _DIGITAL_CONVERTER is not None:
            return _DIGITAL_CONVERTER
        try:
            from docling.datamodel.base_models import InputFormat
            from docling.datamodel.pipeline_options import PdfPipelineOptions
            from docling.document_converter import DocumentConverter, PdfFormatOption

            opts = PdfPipelineOptions(do_ocr=enable_ocr, do_table_structure=True)
            converter = DocumentConverter(
                allowed_formats=[InputFormat.PDF],
                format_options={InputFormat.PDF: PdfFormatOption(pipeline_options=opts)},
            )
            if enable_ocr:
                _OCR_CONVERTER = converter
            else:
                _DIGITAL_CONVERTER = converter
            return converter
        except ImportError:
            logger.warning("[INSTANT_PDF_DOCLING] Docling not installed; skipping Docling engine.")
            return None


def extract_single_page_pdf_bytes(pdf_bytes: bytes, page_index_zero_based: int) -> Optional[bytes]:
    """Extract a single page into an in-memory PDF byte buffer via pypdfium2."""
    try:
        import pypdfium2 as pdfium

        src = pdfium.PdfDocument(pdf_bytes)
        dst = pdfium.PdfDocument.new()
        try:
            dst.import_pages(src, pages=[page_index_zero_based])
            out = io.BytesIO()
            dst.save(out)
            return out.getvalue()
        finally:
            dst.close()
            src.close()
    except Exception as exc:
        logger.debug(f"[INSTANT_PDF_DOCLING] Single-page subset extraction failed: {exc}")
        return None


class DoclingEngine:
    """Thread-safe in-memory Docling converter via DocumentStream (no persistent disk writes)."""

    @staticmethod
    def convert_page_sync(
        pdf_bytes: bytes,
        page_number: int,
        filename: str,
        enable_ocr: bool = False,
    ) -> Tuple[str, bool]:
        """Convert a single page (1-based) using Docling DocumentStream. Returns (markdown, success)."""
        converter = _get_docling_converter(enable_ocr=enable_ocr)
        if converter is None:
            return "", False

        page_bytes = extract_single_page_pdf_bytes(pdf_bytes, page_number - 1)
        if not page_bytes:
            return "", False

        try:
            from docling.datamodel.base_models import DocumentStream

            stream = DocumentStream(name=f"{filename}_p{page_number}.pdf", stream=io.BytesIO(page_bytes))
            result = converter.convert(stream)
            md = result.document.export_to_markdown() if result and result.document else ""
            return (md or "").strip(), bool(md and md.strip())
        except Exception as exc:
            logger.debug(f"[INSTANT_PDF_DOCLING] Conversion failed on page {page_number}: {exc}")
            return "", False

    @staticmethod
    def render_page_png_base64(pdf_bytes: bytes, page_number: int, scale: float = 2.0) -> Optional[str]:
        """Render a single PDF page to base64 PNG in memory for Vision OCR fallback."""
        try:
            import base64
            import pypdfium2 as pdfium

            doc = pdfium.PdfDocument(pdf_bytes)
            try:
                page = doc[page_number - 1]
                bitmap = page.render(scale=scale)
                pil_img = bitmap.to_pil()
                buf = io.BytesIO()
                pil_img.save(buf, format="PNG")
                return base64.b64encode(buf.getvalue()).decode("ascii")
            finally:
                doc.close()
        except Exception as exc:
            logger.debug(f"[INSTANT_PDF_DOCLING] PNG render failed on page {page_number}: {exc}")
            return None
