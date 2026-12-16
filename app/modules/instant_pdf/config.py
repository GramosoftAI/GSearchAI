"""Configuration and privacy policies for the Instant PDF Intelligence module."""

from dataclasses import dataclass, field
from functools import lru_cache
import os


@dataclass(frozen=True)
class PrivacyPolicyConfig:
    """Explicit controls governing external AI transmission and chat-history persistence."""

    allow_external_embeddings: bool = True
    allow_external_reranking: bool = True
    allow_vision_ocr_fallback: bool = True
    strict_local_only: bool = False
    strict_ephemeral_chat_default: bool = False

    def can_use_external_embeddings(self) -> bool:
        return (not self.strict_local_only) and self.allow_external_embeddings

    def can_use_external_reranking(self) -> bool:
        return (not self.strict_local_only) and self.allow_external_reranking

    def can_use_vision_ocr(self) -> bool:
        return (not self.strict_local_only) and self.allow_vision_ocr_fallback


@dataclass(frozen=True)
class InstantPDFConfig:
    """Runtime limits, queue bounds, TTLs, and ephemeral backend configuration."""

    # Upload & PDF structural limits
    max_file_size_bytes: int = 25 * 1024 * 1024  # 25 MB
    memory_buffer_limit_bytes: int = 15 * 1024 * 1024  # 15 MB kept in-RAM; larger streams use encrypted/isolated temp dir
    max_pages: int = 150
    max_docs_per_session: int = 5
    max_docs_per_agent: int = 10
    max_total_memory_bytes: int = 256 * 1024 * 1024  # 256 MB global ephemeral budget per worker

    # Processing queue & concurrency
    max_queue_size: int = 32
    max_concurrent_jobs: int = 3
    worker_threads: int = 3
    processing_timeout_seconds: float = 120.0
    upload_chunk_size: int = 64 * 1024  # 64 KB

    # Ephemeral store & TTL
    ephemeral_store_backend: str = "memory"  # "memory" | "redis_ephemeral"
    enable_ephemeral_disk_cache: bool = True  # Restart- & multi-worker-safe OS temp store with strict TTL
    agent_temp_dir_name: str = "gsearch_agent_ephem"
    redis_url: str = "redis://localhost:6379"
    ttl_seconds: int = 86400  # 24 hours across agent conversations (refreshed on access)
    reaper_interval_seconds: int = 60
    temp_dir_prefix: str = "gsearch_ephem_"

    # Page diagnostics thresholds
    min_digital_chars_per_page: int = 40
    max_garbled_char_ratio: float = 0.15
    max_image_coverage_for_digital: float = 0.85

    # Chunking & retrieval
    chunk_max_tokens: int = 450
    chunk_overlap_tokens: int = 60
    retrieval_top_k: int = 12
    rerank_top_n: int = 6
    max_context_chunks: int = 8

    # Privacy policy
    privacy: PrivacyPolicyConfig = field(default_factory=PrivacyPolicyConfig)


@lru_cache()
def get_instant_pdf_config() -> InstantPDFConfig:
    """Load InstantPDFConfig from environment variables with safe defaults."""
    def _bool(name: str, default: bool) -> bool:
        val = os.getenv(name)
        if val is None:
            return default
        return val.strip().lower() in ("1", "true", "yes", "on")

    def _int(name: str, default: int) -> int:
        val = os.getenv(name)
        return int(val) if val and val.strip().isdigit() else default

    privacy = PrivacyPolicyConfig(
        allow_external_embeddings=_bool("INSTANT_PDF_ALLOW_EXTERNAL_EMBEDDINGS", True),
        allow_external_reranking=_bool("INSTANT_PDF_ALLOW_EXTERNAL_RERANKING", True),
        allow_vision_ocr_fallback=_bool("INSTANT_PDF_ALLOW_VISION_OCR", True),
        strict_local_only=_bool("INSTANT_PDF_STRICT_LOCAL_ONLY", False),
        strict_ephemeral_chat_default=_bool("INSTANT_PDF_STRICT_EPHEMERAL_CHAT", False),
    )

    backend = os.getenv("INSTANT_PDF_STORE_BACKEND", "memory").strip().lower()
    if backend not in ("memory", "redis_ephemeral"):
        backend = "memory"

    return InstantPDFConfig(
        max_file_size_bytes=_int("INSTANT_PDF_MAX_SIZE_MB", 25) * 1024 * 1024,
        max_pages=_int("INSTANT_PDF_MAX_PAGES", 150),
        max_docs_per_session=_int("INSTANT_PDF_MAX_DOCS_PER_SESSION", 5),
        max_docs_per_agent=_int("INSTANT_PDF_MAX_DOCS_PER_AGENT", 10),
        max_concurrent_jobs=_int("INSTANT_PDF_MAX_CONCURRENT_JOBS", 3),
        ttl_seconds=_int("INSTANT_PDF_TTL_SECONDS", 86400),
        ephemeral_store_backend=backend,
        enable_ephemeral_disk_cache=_bool("INSTANT_PDF_EPHEMERAL_DISK_CACHE", True),
        redis_url=os.getenv("REDIS_URL", "redis://localhost:6379"),
        privacy=privacy,
    )
