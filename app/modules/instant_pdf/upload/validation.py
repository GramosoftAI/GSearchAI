"""PDF structural, security, and limit validation."""

from dataclasses import dataclass
import io
import os
import re
from typing import Optional

from ..config import InstantPDFConfig, get_instant_pdf_config
from ..exceptions import (
    CorruptedPDFError,
    EncryptedPDFError,
    InvalidFileTypeError,
    LimitExceededError,
)


PDF_MAGIC = b"%PDF-"
_SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._\- ()]")


@dataclass
class ValidationResult:
    filename: str
    page_count: int
    file_size_bytes: int


class PDFValidator:
    """Validates uploaded PDFs against magic bytes, encryption, corruption, and size/page limits."""

    def __init__(self, config: Optional[InstantPDFConfig] = None):
        self.config = config or get_instant_pdf_config()

    @staticmethod
    def sanitize_filename(filename: Optional[str]) -> str:
        base = os.path.basename((filename or "document.pdf").strip())
        cleaned = _SAFE_FILENAME_RE.sub("_", base)
        if not cleaned.lower().endswith(".pdf"):
            cleaned = f"{cleaned}.pdf"
        return cleaned[:180]

    @staticmethod
    def check_magic_bytes(header: bytes) -> None:
        if not header or not header.lstrip(b"\xef\xbb\xbf\r\n\t ").startswith(PDF_MAGIC):
            raise InvalidFileTypeError("Invalid file signature: expected a PDF document (%PDF-).")

    def validate_bytes(self, pdf_bytes: bytes, filename: str, content_type: Optional[str] = None) -> ValidationResult:
        if content_type and content_type.lower() not in (
            "application/pdf",
            "application/x-pdf",
            "application/octet-stream",
            "binary/octet-stream",
        ):
            raise InvalidFileTypeError(f"Unsupported content type '{content_type}'. Only PDF is supported.")

        size = len(pdf_bytes)
        if size == 0:
            raise CorruptedPDFError("Uploaded PDF file is empty.")
        if size > self.config.max_file_size_bytes:
            max_mb = self.config.max_file_size_bytes // (1024 * 1024)
            raise LimitExceededError(f"PDF exceeds maximum allowed size of {max_mb} MB.")

        self.check_magic_bytes(pdf_bytes[:32])
        page_count = self._inspect_pdf_structure(pdf_bytes)

        if page_count <= 0:
            raise CorruptedPDFError("PDF contains zero readable pages.")
        if page_count > self.config.max_pages:
            raise LimitExceededError(
                f"PDF has {page_count} pages, exceeding the instant-analysis limit of {self.config.max_pages} pages."
            )

        return ValidationResult(
            filename=self.sanitize_filename(filename),
            page_count=page_count,
            file_size_bytes=size,
        )

    def _inspect_pdf_structure(self, pdf_bytes: bytes) -> int:
        """Inspect PDF structure with pypdfium2 (primary) or pdfplumber (fallback)."""
        try:
            import pypdfium2 as pdfium

            doc = pdfium.PdfDocument(pdf_bytes)
            try:
                return len(doc)
            finally:
                doc.close()
        except Exception as exc:
            msg = str(exc).lower()
            if "password" in msg or "encrypt" in msg or "incorrect password" in msg:
                raise EncryptedPDFError() from exc
            # Fallback to pdfplumber in case pypdfium2 hit an edge-case syntax
            try:
                import pdfplumber

                with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
                    return len(pdf.pages)
            except Exception as inner_exc:
                inner_msg = str(inner_exc).lower()
                if "password" in inner_msg or "encrypt" in inner_msg or "pdfpassword" in inner_msg:
                    raise EncryptedPDFError() from inner_exc
                raise CorruptedPDFError(f"Unable to parse PDF structure: {inner_exc}") from inner_exc
