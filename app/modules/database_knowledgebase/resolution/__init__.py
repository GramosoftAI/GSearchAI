"""Hybrid Column & Metric Resolution Package (Section 1: Column Names Don't Match)"""

from .profiler import TableColumnProfiler, is_column_sensitive
from .drafter import ColumnDescriptionDrafter
from .indexer import ColumnCatalogIndexer, build_column_index_text, build_metric_index_text
from .resolver import (
    ColumnResolutionService,
    ColumnResolutionOutcome,
    ColumnMatch,
    MetricMatch,
    extract_business_terms,
    MIN_COLUMN_MATCH_THRESHOLD,
)
from .sql_catalog_validator import SQLCatalogValidator, SQLCatalogValidationError
from .value_normalizer import convert_date_phrases, convert_number_phrases, normalize_identifier
from .value_indexer import ValueIndexBuilder, classify_text_column
from .value_resolver import ValueResolutionService, ValueResolutionOutcome, ValueCandidate

__all__ = [
    "TableColumnProfiler",
    "is_column_sensitive",
    "ColumnDescriptionDrafter",
    "ColumnCatalogIndexer",
    "build_column_index_text",
    "build_metric_index_text",
    "ColumnResolutionService",
    "ColumnResolutionOutcome",
    "ColumnMatch",
    "MetricMatch",
    "extract_business_terms",
    "MIN_COLUMN_MATCH_THRESHOLD",
    "SQLCatalogValidator",
    "SQLCatalogValidationError",
    "convert_date_phrases",
    "convert_number_phrases",
    "normalize_identifier",
    "ValueIndexBuilder",
    "classify_text_column",
    "ValueResolutionService",
    "ValueResolutionOutcome",
    "ValueCandidate",
]
