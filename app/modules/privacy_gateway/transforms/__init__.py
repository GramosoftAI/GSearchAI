"""Sensitive data transformation primitives (masking, irreversible redaction, scoping)."""

from .masker import PlaceholderMasker
from .placeholder_manager import RequestMappingScope, RestorationAuthorizer
from .redactor import IrreversibleRedactor

__all__ = [
    "IrreversibleRedactor",
    "PlaceholderMasker",
    "RequestMappingScope",
    "RestorationAuthorizer",
]
