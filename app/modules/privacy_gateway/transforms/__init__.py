"""Sensitive data transformation primitives (masking, irreversible redaction, scoping)."""

from .masker import PlaceholderMasker
from .placeholder_manager import RequestMappingScope, RestorationAuthorizer
from .policy_transformer import PolicyAwareTransformer, generalize_value
from .redactor import IrreversibleRedactor

__all__ = [
    "IrreversibleRedactor",
    "PlaceholderMasker",
    "PolicyAwareTransformer",
    "RequestMappingScope",
    "RestorationAuthorizer",
    "generalize_value",
]
