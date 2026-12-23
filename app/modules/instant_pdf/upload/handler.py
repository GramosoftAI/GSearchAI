"""Streamed, size-bounded upload handler for Instant PDF Intelligence."""

from dataclasses import dataclass
import hashlib
import io
import os
from typing import Optional
from fastapi import UploadFile

from ..cleanup.cleanup_manager import CleanupManager
from ..config import InstantPDFConfig, get_instant_pdf_config
from ..exceptions import InvalidFileTypeError, LimitExceededError
from .validation import PDFValidator, ValidationResult


@dataclass
class EphemeralUploadPayload:
    """Holds validated PDF bytes either in-memory or in an isolated ephemeral temp file."""

    filename: str
    page_count: int
    file_size_bytes: int
    file_hash: str = ""
    pdf_bytes: Optional[bytes] = None
    temp_dir: Optional[str] = None
    temp_file_path: Optional[str] = None

    def read_bytes(self) -> bytes:
        if self.pdf_bytes is not None:
            return self.pdf_bytes
        if self.temp_file_path and os.path.exists(self.temp_file_path):
            with open(self.temp_file_path, "rb") as f:
                return f.read()
        raise FileNotFoundError("Ephemeral upload payload has already been purged.")

    def discard_raw_bytes(self) -> None:
        """Release raw PDF bytes from RAM and wipe any temporary upload file."""
        self.pdf_bytes = None
        if self.temp_dir:
            CleanupManager.remove_temp_dir(self.temp_dir)
            self.temp_dir = None
            self.temp_file_path = None


class EphemeralUploadHandler:
    """Streams incoming UploadFile with strict byte limits and zero persistent storage."""

    def __init__(self, config: Optional[InstantPDFConfig] = None):
        self.config = config or get_instant_pdf_config()
        self.validator = PDFValidator(self.config)

    async def receive_and_validate(self, upload_file: UploadFile) -> EphemeralUploadPayload:
        filename = self.validator.sanitize_filename(upload_file.filename)
        if not (upload_file.filename or "").lower().endswith(".pdf") and upload_file.content_type not in (
            "application/pdf",
            "application/x-pdf",
        ):
            # Allow octet-stream only if magic bytes match below
            if upload_file.content_type not in ("application/octet-stream", "binary/octet-stream", None, ""):
                raise InvalidFileTypeError("Only PDF files are supported.")

        buffer = io.BytesIO()
        total_bytes = 0
        chunk_size = self.config.upload_chunk_size
        temp_dir: Optional[str] = None
        temp_file_path: Optional[str] = None
        temp_fp = None

        try:
            while True:
                chunk = await upload_file.read(chunk_size)
                if not chunk:
                    break
                if total_bytes == 0:
                    self.validator.check_magic_bytes(chunk[:32])

                total_bytes += len(chunk)
                if total_bytes > self.config.max_file_size_bytes:
                    max_mb = self.config.max_file_size_bytes // (1024 * 1024)
                    raise LimitExceededError(f"PDF exceeds maximum allowed size of {max_mb} MB.")

                if temp_fp is None and total_bytes > self.config.memory_buffer_limit_bytes:
                    # Spill to isolated 0o700 ephemeral directory only for very large PDFs
                    temp_dir = CleanupManager.create_ephemeral_dir(self.config.temp_dir_prefix)
                    temp_file_path = os.path.join(temp_dir, "upload.pdf")
                    temp_fp = open(temp_file_path, "wb")
                    temp_fp.write(buffer.getvalue())
                    buffer.close()
                    buffer = None  # type: ignore

                if temp_fp is not None:
                    temp_fp.write(chunk)
                else:
                    buffer.write(chunk)

            if temp_fp is not None:
                temp_fp.flush()
                temp_fp.close()
                temp_fp = None
                with open(temp_file_path, "rb") as f:
                    raw_bytes = f.read()
                validation: ValidationResult = self.validator.validate_bytes(
                    raw_bytes, filename, upload_file.content_type
                )
                return EphemeralUploadPayload(
                    filename=validation.filename,
                    page_count=validation.page_count,
                    file_size_bytes=validation.file_size_bytes,
                    file_hash=hashlib.sha256(raw_bytes).hexdigest(),
                    pdf_bytes=None,
                    temp_dir=temp_dir,
                    temp_file_path=temp_file_path,
                )

            raw_bytes = buffer.getvalue()
            buffer.close()
            validation = self.validator.validate_bytes(raw_bytes, filename, upload_file.content_type)
            return EphemeralUploadPayload(
                filename=validation.filename,
                page_count=validation.page_count,
                file_size_bytes=validation.file_size_bytes,
                file_hash=hashlib.sha256(raw_bytes).hexdigest(),
                pdf_bytes=raw_bytes,
            )
        except Exception:
            if temp_fp is not None:
                try:
                    temp_fp.close()
                except Exception:
                    pass
            if temp_dir:
                CleanupManager.remove_temp_dir(temp_dir)
            if buffer is not None:
                try:
                    buffer.close()
                except Exception:
                    pass
            raise
        finally:
            try:
                await upload_file.close()
            except Exception:
                pass
