"""OCR escalation engine: local Docling OCR first, optional Vision OCR fallback per privacy policy."""

import asyncio
import logging
from typing import Optional, Tuple

from ..config import InstantPDFConfig, get_instant_pdf_config
from .docling_engine import DoclingEngine

logger = logging.getLogger(__name__)


class OCREngine:
    """Applies local Docling OCR first and respects PrivacyPolicyConfig for Vision OCR fallback."""

    def __init__(self, config: Optional[InstantPDFConfig] = None):
        self.config = config or get_instant_pdf_config()

    async def ocr_page(
        self,
        pdf_bytes: bytes,
        page_number: int,
        filename: str,
    ) -> Tuple[str, str]:
        """Run OCR on a single 1-based page. Returns (extracted_markdown, method)."""
        # 1. Local Docling OCR (in-memory DocumentStream, zero external data transmission)
        md, ok = await asyncio.to_thread(
            DoclingEngine.convert_page_sync,
            pdf_bytes,
            page_number,
            filename,
            True,
        )
        if ok and len(md) >= self.config.min_digital_chars_per_page:
            return md, "docling_ocr"

        # 2. Optional Vision OCR fallback if policy permits
        if not self.config.privacy.can_use_vision_ocr():
            return md, "docling_ocr_partial" if md else "ocr_skipped_by_policy"

        b64_png = await asyncio.to_thread(DoclingEngine.render_page_png_base64, pdf_bytes, page_number)
        if not b64_png:
            return md, "docling_ocr_partial"

        try:
            from app.core.llm.deepinfra_llm import DeepInfraLLMClient

            llm = DeepInfraLLMClient.get_instance()
            vision_text = await llm.vision_ocr(
                image_base64=b64_png,
                prompt=(
                    "Transcribe all text, headings, and tables from this PDF page accurately into clean Markdown. "
                    "Preserve numbers and table columns. Output only the extracted content."
                ),
            )
            cleaned = (vision_text or "").strip()
            if cleaned:
                return cleaned, "vision_ocr"
        except Exception as exc:
            logger.debug(f"[INSTANT_PDF_OCR] Vision OCR fallback failed on page {page_number}: {exc}")

        return md, "docling_ocr_partial"
