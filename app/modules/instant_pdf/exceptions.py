"""Typed domain exceptions for the Instant PDF Intelligence module."""


class InstantPDFError(Exception):
    """Base exception for Instant PDF errors."""

    def __init__(self, message: str, status_code: int = 400, code: str = "instant_pdf_error"):
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.code = code


class InvalidFileTypeError(InstantPDFError):
    def __init__(self, message: str = "Only valid PDF files are supported."):
        super().__init__(message, status_code=415, code="invalid_file_type")


class EncryptedPDFError(InstantPDFError):
    def __init__(self, message: str = "Password-protected or encrypted PDFs are not supported."):
        super().__init__(message, status_code=422, code="encrypted_pdf")


class CorruptedPDFError(InstantPDFError):
    def __init__(self, message: str = "The uploaded PDF appears to be corrupted or unreadable."):
        super().__init__(message, status_code=422, code="corrupted_pdf")


class LimitExceededError(InstantPDFError):
    def __init__(self, message: str = "Document or session resource limit exceeded."):
        super().__init__(message, status_code=413, code="limit_exceeded")


class DocumentNotFoundError(InstantPDFError):
    def __init__(self, message: str = "Ephemeral document not found or expired."):
        super().__init__(message, status_code=404, code="document_not_found")


class DocumentNotReadyError(InstantPDFError):
    def __init__(self, message: str = "Document is still processing. Please wait until it is ready."):
        super().__init__(message, status_code=409, code="document_not_ready")


class ProcessingQueueFullError(InstantPDFError):
    def __init__(self, message: str = "PDF processing queue is currently full. Please retry shortly."):
        super().__init__(message, status_code=503, code="queue_full")
