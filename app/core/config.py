"""Production-grade configuration system using Pydantic BaseSettings (reloaded)"""



from pydantic_settings import BaseSettings

from typing import Optional

from functools import lru_cache

import logging



logger = logging.getLogger(__name__)





class Settings(BaseSettings):

    """

    Main application settings loaded from .env file.



    Do NOT hardcode any sensitive values.

    Load all secrets from environment variables.

    """



    # ============= APPLICATION CORE =============

    app_name: str = "GraphMind"

    app_version: str = "1.0.0"

    app_env: str = "development"  # development, staging, production

    debug: bool = False
    
    # ============= DATABASE ARCHITECTURE TOGGLE =============
    old_database: bool = False  # If True, use old 7-stage profiling pipeline. If False, use new fast Grounded Docs architecture.

    # ============= CONNECTOR FEATURE FLAGS =============
    enable_gmail_connector: bool = False  # Feature flag: Enable Gmail connector. Default False for Google OAuth verification.

    # ============= EXPERIMENTAL FEATURES =============
    chunking_v2_enabled: bool = False
    chunking_v2_kb_ids: str = ""  # Comma separated list of KB IDs
    schema_cheat_sheet_enabled: bool = False
    schema_cheat_sheet_kb_ids: str = "c32fb444-883e-4f68-a1d9-8125c8f84c7e"  # Default on for target test KB
    enable_phase2_knowledge_layer: bool = False
    phase2_job_stale_threshold_seconds: int = 900  # Default 15 minutes
    phase2_profiler_stats_max_age_days: int = 7  # Re-profile stats after 7 days
    phase2_enrich_llm_timeout_seconds: float = 120.0  # Per-table LLM call timeout
    phase2_enrich_max_retries: int = 2  # Max retries per table in enrich stage
    phase2_enrich_max_concurrency: int = 8  # Max concurrency for table enrichment
    phase2_manual_inline_fallback: bool = True  # If True and Redis unavailable, allow running inline/local
    db_kb_insufficient_schema_guard_enabled: bool = False
    db_kb_min_table_retrieval_score: float = 0.30
    db_kb_min_planner_confidence: float = 0.20
    db_kb_guard_min_top1_score: float = 0.030  # Calibrated: positives min 0.0330, negatives absent 0.0284
    db_kb_guard_min_margin: float = 0.0010     # Calibrated: positives min 0.0013
    db_kb_guard_require_table_signal: bool = True
    candidate_pruning_score_ratio: float = 0.5
    candidate_pruning_max_hops: int = 2
    value_index_distinct_cap: int = 20000
    embedding_warmup_interval_seconds: float = 45.0
    # ============= SERVER SETTINGS =============



    host: str = "0.0.0.0"

    port: int = 8000

    FRONTEND_URL: str = "http://localhost:3000"



    # ============= EXTERNAL ALERTS & SLACK =============
    slack_webhook_url: Optional[str] = None
    slack_client_id: Optional[str] = None
    slack_client_secret: Optional[str] = None
    slack_signing_secret: Optional[str] = None
    slack_token_encryption_key: Optional[str] = None
    
    # ============= GCRAWL API =============
    gcrawl_api_key: Optional[str] = None
    gcrawl_timeout: int = 60
    gcrawl_retry: int = 3
    gcrawl_enabled: bool = True
    website_acquisition_provider: str = "gcrawl_v2"
    gcrawl_concurrency: int = 10
    gcrawl_url_timeout: int = 20
    # ============= REDIS (ARQ) =============
    redis_url: str = "redis://localhost:6379"

    # ============= POSTGRESQL ASYNC =============

    postgres_user: str

    postgres_password: str

    postgres_host: str = "localhost"

    postgres_port: int = 5432

    postgres_db: str = "graphmind"
    postgres_uri: Optional[str] = None
    postgres_require_non_superuser: bool = False
    postgres_migration_user: Optional[str] = None
    postgres_migration_password: Optional[str] = None



    @property

    def database_url(self) -> str:

        """Construct async PostgreSQL URL from components"""

        import urllib.parse
        host = "127.0.0.1" if self.postgres_host in ("localhost", "127.0.0.1") else self.postgres_host
        encoded_pw = urllib.parse.quote_plus(urllib.parse.unquote_plus(self.postgres_password))
        return f"postgresql+asyncpg://{self.postgres_user}:{encoded_pw}@{host}:{self.postgres_port}/{self.postgres_db}"



    postgres_echo: bool = False  # Log SQL queries in debug mode

    postgres_pool_size: int = 10  # Connection pool size

    postgres_pool_recycle: int = 3600  # Recycle connections after 1 hour

    postgres_max_overflow: int = 20
    
    hnsw_ef_search: int = 100  # Default ef_search for HNSW vector search



    # ============= NEO4J GRAPH DATABASE =============

    neo4j_uri: str  # e.g., bolt://localhost:7687

    neo4j_user: str

    neo4j_password: str

    neo4j_pool_size: int = 10

    neo4j_max_connection_lifetime: int = 3600  # seconds



    # ============= GOOGLE OAUTH =============
    google_client_id: Optional[str] = None
    google_client_secret: Optional[str] = None
    google_client_ids: Optional[str] = None  # Comma-separated list of allowed client IDs (e.g. Web, iOS, Android)

    # ============= JWT / SECURITY =============

    jwt_secret_key: str  # Must be strong and long (32+ chars)

    jwt_algorithm: str = "HS256"

    access_token_expire_minutes: int = 30

    refresh_token_expire_days: int = 7



    def validate_jwt_secret(self) -> None:

        """CRITICAL: Validate JWT secret on startup."""

        if len(self.jwt_secret_key) < 32:

            raise ValueError(

                f"JWT_SECRET_KEY too short: {len(self.jwt_secret_key)} chars. "

                f"Minimum 32 characters required for HS256 security. "

                f"Generated secure key: {self._generate_secure_key()}"

            )



    @staticmethod

    def _generate_secure_key() -> str:

        """Generate a secure random key for JWT_SECRET_KEY."""

        import secrets



        return secrets.token_urlsafe(32)  # ~43 chars base64-encoded



    # Password security

    password_min_length: int = 8

    password_require_uppercase: bool = True

    password_require_lowercase: bool = True

    password_require_digits: bool = True

    password_require_special: bool = False



    # ============= ENCRYPTION (PER-TENANT) =============

    encryption_algorithm: str = (

        "fernet"  # Keep as fernet for per-tenant symmetric encryption

    )

    # Individual tenant keys loaded from environment: TENANT_<tenant_id>_ENCRYPTION_KEY



    # ============= DEEPINFRA & LLM CONFIGURATION =============
    deepinfra_api_key: str = ""
    deepinfra_api_url: str = "https://api.deepinfra.com/v1/openai"

    # --- Primary Model Stack ---
    model_embedding: str = "BAAI/bge-large-en-v1.5"
    embedding_dimension: int = 1024
    embedding_warmup_enabled: bool = True
    embedding_warmup_delay_seconds: float = 1.0
    embedding_warmup_timeout_seconds: float = 15.0

    model_intent: str = "meta-llama/Meta-Llama-3.1-8B-Instruct-Turbo"
    max_tokens_intent: int = 512

    model_extraction: str = "deepseek-ai/DeepSeek-V4-Flash"
    max_tokens_extraction: int = 512

    model_nl_to_cypher: str = "openai/gpt-oss-120b"
    max_tokens_nl_to_cypher: int = 256

    model_reranker: str = "Qwen/Qwen3-Reranker-4B"
    max_tokens_reranker: int = 8

    model_memory: str = "meta-llama/Llama-3.1-8B-Instruct-Turbo"
    max_tokens_memory: int = 512

    model_answer: str = "deepseek-ai/DeepSeek-V3"
    model_answer_fallback: str = "deepseek-ai/DeepSeek-V3"
    model_answer_try: int = 3
    max_tokens_answer: int = 4096

    model_vision: str = "meta-llama/Llama-3.2-11B-Vision-Instruct"
    max_tokens_vision: int = 1024
    
    model_tabular: str = "meta-llama/Llama-3.3-70B-Instruct-Turbo"
    max_tokens_tabular: int = 2048

    # --- Budget Fallbacks ---
    fallback_mode: bool = False
    model_extraction_fallback: str = "meta-llama/Llama-3.1-8B-Instruct-Turbo"
    model_nl_to_cypher_fallback: str = "openai/gpt-oss-20b"
    model_reranker_fallback: str = "Qwen/Qwen3-Reranker-0.6B"
    model_answer_fallback: str = "deepseek-ai/DeepSeek-V3"

    # --- Concurrency ---
    llm_live_concurrency: int = 10
    llm_background_concurrency: int = 5

    # ============= HYBRID SEARCH & RRF CONFIGURATION =============
    enable_hybrid_search: bool = True
    rrf_k: int = 60
    hybrid_vector_top_k: int = 50
    hybrid_fts_top_k: int = 50
    hybrid_candidate_pool_size: int = 30
    stitch_window: int = 1
    rag_final_chunk_limit: int = 20


    # --- Legacy properties for backwards compatibility ---
    @property
    def embedding_model(self) -> str:
        return self.model_embedding

    @property
    def deepinfra_llm_model(self) -> str:
        return self.model_answer

    # Helper: resolve active model for a stage, honouring fallback mode
    def active_model(self, stage: str) -> str:
        fallback_stages = {"extraction", "nl_to_cypher", "reranker"}
        if self.fallback_mode and stage in fallback_stages:
            return getattr(self, f"model_{stage}_fallback")
        return getattr(self, f"model_{stage}")



    # ============= EMAIL SMTP SETTINGS =============

    email_host: str = ""

    email_port: int = 587

    email_username: str = ""

    email_password: str = ""

    email_from: str = ""



    # ============= EXTERNAL SERVICES =============

    sql_generation_model: str = "Qwen/Qwen3-Coder-480B-A35B-Instruct-Turbo"
    sql_generation_model_fallback: str = "deepseek-ai/DeepSeek-V3"
    db_kb_chat_memory_enabled: bool = True

    llm_gateway_api_key: Optional[str] = None
    gdocz_api_key: Optional[str] = None  # For PDF  Markdown extraction (primary)

    # ============= AWS S3 =============
    aws_region: Optional[str] = None
    aws_access_key_id: Optional[str] = None
    aws_secret_access_key: Optional[str] = None
    aws_s3_bucket: Optional[str] = None



    # ============= LOGGING =============

    log_level: str = "INFO"

    log_format: str = "json"  # json or text



    # ============= EMAIL SMTP =============
    email_host: Optional[str] = None
    email_port: int = 465
    email_username: Optional[str] = None
    email_password: Optional[str] = None
    email_from: Optional[str] = None



    # ============= WEB CRAWLER API =============

    crawler_api_url: Optional[str] = None

    crawler_api_key: Optional[str] = None

    crawler_mode: str = "single"  # single or all (up to 10)

    crawler_enable_md: bool = True  # Always receive in markdown format



    # ============= GCRAWL API =============

    gcrawl_enabled: bool = True

    gcrawl_timeout: int = 30

    gcrawl_retry: int = 1



    # ============= FEATURE FLAGS (PHASE SWITCHING) =============

    # Phase 2 (MVP): Hash-based embeddings, regex entity extraction

    # Phase 3 (Prod): Real DeepInfra embeddings, LLM entity extraction

    # These flags enable gradual rollout, A/B testing, rollback safety



    use_real_embeddings: bool = False  # Phase 3: Switch to DeepInfra API

    use_llm_entity_extraction: bool = False  # Phase 3: Switch to LLM-based

    new_query_pipeline_enabled: bool = False  # Feature flag: Enable new Phase 2-5 pipeline as primary path

    shadow_query_pipeline_enabled: bool = True  # Feature flag: Enable shadow mode execution of new pipeline

    enable_pdf_fallback: bool = True  # Enable/disable heavy LLM fallback/pdfplumber mechanisms when Gdocz fails/is not configured

    enable_billing: bool = False  # Billing system toggle (per-tenant cost tracking)

    reset_db_on_start: bool = False  # DANGEROUS: Only True in development for testing

    reset_graph_db_on_start: bool = False  # DANGEROUS: Wipes Neo4j on startup

    reset_s3_on_start: bool = False  # DANGEROUS: Deletes S3 files on startup when resetting database



    # ============= PHASE 4A: KNOWLEDGE INTELLIGENCE =============

    # Triplet extraction: LLM extracts (Subject, Predicate, Object) from chunks

    # Runs as POST-INGESTION hook  existing pipeline unaffected when disabled

    use_triplet_extraction: bool = False  # Phase 4A: Enable triplet graph construction

    triplet_max_per_chunk: int = 10  # Max triplets to extract per chunk

    triplet_retrieval_top_k: int = 15  # Triplets to retrieve during RAG query

    enable_server_side_triplet_cosine: bool = True  # Phase 2: Experimental server-side Neo4j cosine similarity for TripletRetriever

    use_personal_memory: bool = False  # Phase 5: Enable user-specific personalization (Mem0 Pattern)



    # ============= LLM OPTIMIZATIONS =============
    ingestion_llm_concurrency: int = 35  # Max parallel LLM extractions
    ingestion_llm_timeout: float = 60.0  # Optimized timeout for fail-fast extraction
    enable_thinking: bool = False  # Enable/disable thinking/reasoning mode in LLM calls

    

    # ============= SCHEMA-GROUNDED ENTITY RESOLUTION =============
    entity_resolution_mode: str = "schema_grounded"  # "legacy" | "schema_grounded"
    entity_resolution_embedding_weight: float = 0.75
    entity_resolution_fuzzy_weight: float = 0.25
    entity_resolution_high_threshold: float = 0.75
    entity_resolution_medium_threshold: float = 0.50
    entity_resolution_low_threshold: float = 0.30

    # ============= DATABASE UNDERSTANDING & KNOWLEDGEBASE CONFIG =============
    database_understanding_mode: str = "universal"  # "legacy" or "universal"
    entity_resolution_mode: str = "schema_grounded"  # "schema_grounded" or "lexical"

    # ============= SIMILARITY SEARCH CONFIG =============

    # Hybrid mode: Use O(n) for small KBs, vector index for large

    similarity_brute_force_threshold: int = 2000  # Vectorized computation can handle >2000 chunks

    similarity_min_threshold: float = 0.5  # Only link chunks with >50% similarity

    max_similar_per_chunk: int = 5  # Cap edges per chunk to keep graph clean

    noisy_words_min_score_threshold: float = 0.3
    # Relevance filtering: reranker score floor under which candidate chunks are classified as ambient noise
    # and bypassed if knowledge graph triplets are present as clean evidence
    rag_graph_noise_floor: float = 0.10
    rag_rerank_min_score: float = 0.0  # Quality floor for reranked chunks (0.0 = disabled)



    # ============= RATE LIMITING =============

    rate_limit_enabled: bool = True

    rate_limit_requests_per_minute: int = 60

    rate_limit_requests_per_hour: int = 1000



    # ============= SLACK INTEGRATION =============
    slack_client_id: Optional[str] = None
    slack_client_secret: Optional[str] = None
    slack_signing_secret: Optional[str] = None
    slack_redirect_uri: Optional[str] = None
    slack_token_encryption_key: Optional[str] = None

    # ============= DATABASE KNOWLEDGEBASE & RETRIEVAL GUARD =============
    db_kb_insufficient_schema_guard_enabled: bool = False
    db_kb_guard_min_top1_score: float = 0.030
    db_kb_guard_min_margin: float = 0.0010
    db_kb_guard_require_table_signal: bool = True
    candidate_pruning_score_ratio: float = 0.5
    candidate_pruning_max_hops: int = 2
    value_index_distinct_cap: int = 20000
    embedding_warmup_interval_seconds: float = 45.0
    db_kb_deterministic_sql_enabled: bool = True
    db_kb_deterministic_answer_enabled: bool = True
    db_kb_pipeline_mode: str = "grounded_docs"  # "grounded_docs" (D:\DB\main architecture) or "legacy_planner"
    db_kb_visualization_enabled: bool = True
    db_kb_visualization_ttl_seconds: int = 900
    db_kb_visualization_max_payload_bytes: int = 2_097_152

    # ============= LANGFUSE OBSERVABILITY (APPLICATION-WIDE) =============
    langfuse_enabled: bool = False
    langfuse_public_key: Optional[str] = None
    langfuse_secret_key: Optional[str] = None
    langfuse_base_url: Optional[str] = None
    langfuse_environment: str = "development"
    langfuse_release: Optional[str] = None
    langfuse_sample_rate: float = 1.0
    langfuse_timeout_seconds: int = 5
    langfuse_flush_at: int = 16
    langfuse_flush_interval: float = 2.0
    langfuse_redact_content: bool = False
    langfuse_capture_full_text: bool = False
    langfuse_input_preview_chars: int = 500
    langfuse_output_preview_chars: int = 800
    langfuse_trace_embed: bool = False
    langfuse_trace_background_jobs: bool = True
    langfuse_trace_ingestion_chunks: bool = False
    langfuse_trace_unparented_gateway: bool = True
    langfuse_service_name: str = "gsearchai-backend"

    # ============= PRIVACY GATEWAY (PHASE 1 & 2) =============
    privacy_gateway_enabled: bool = True
    privacy_gateway_fail_closed: bool = True
    privacy_gateway_enable_presidio: bool = True
    privacy_gateway_spacy_model: str = "en_core_web_sm"
    privacy_gateway_confidence_threshold: float = 0.60
    privacy_gateway_default_mode: str = "mask"
    privacy_gateway_persistent_mappings_enabled: bool = False
    privacy_gateway_master_key: Optional[str] = None
    privacy_gateway_active_key_id: str = "pgw-kek-v1"
    privacy_gateway_keyring_json: Optional[str] = None
    privacy_gateway_provider_receipt_key: Optional[str] = None
    privacy_gateway_provider_receipt_max_age_seconds: int = 300
    privacy_gateway_default_mapping_ttl_seconds: int = 3600
    privacy_gateway_max_mapping_ttl_seconds: int = 86400
    privacy_gateway_cleanup_batch_size: int = 500
    privacy_gateway_audit_enabled: bool = True

    # ============= CORS =============


    # SECURITY: Never use "*" in production (allows any origin + credentials)

    cors_origins: list = ["*"]  # DEV ONLY - Change in production

    cors_credentials: bool = True

    cors_methods: list = ["*"]

    cors_headers: list = ["*"]



    def validate_cors(self) -> None:

        """CRITICAL: Validate CORS in production."""

        if self.app_env == "production" and "*" in self.cors_origins:

            raise ValueError(

                "CORS_ORIGINS contains '*' in production. "

                "This is a critical security issue (allows any origin + credentials). "

                "Set specific origins: CORS_ORIGINS=['https://example.com']"

            )



    def validate_similarity_search(self) -> None:

        """Validate similarity search configuration."""

        if self.max_similar_per_chunk <= 0:

            raise ValueError(

                f"max_similar_per_chunk must be > 0, got {self.max_similar_per_chunk}. "

                f"This controls the maximum number of semantic edges per chunk. "

                f"Recommended: 5 (prevents dense graph while keeping good coverage)."

            )



        if self.similarity_brute_force_threshold <= 0:

            raise ValueError(

                f"similarity_brute_force_threshold must be > 0, got {self.similarity_brute_force_threshold}. "

                f"This is the KB size threshold for using O(n) similarity computation. "

                f"Recommended: 500 (small KBs get full accuracy, large KBs defer to Phase 3 vector index)."

            )



        if self.similarity_min_threshold < 0 or self.similarity_min_threshold > 1.0:

            raise ValueError(

                f"similarity_min_threshold must be in [0, 1], got {self.similarity_min_threshold}. "

                f"This controls semantic relationship threshold (0=all, 1=identical only). "

                f"Recommended: 0.7 (link chunks with >70% semantic similarity)."

            )



    def validate_configuration(self) -> None:

        """

        Validate all configuration at startup.



        CRITICAL: This runs when settings are first loaded.

        If validation fails, the application will NOT start.

        """

        try:

            # Validate JWT security

            self.validate_jwt_secret()



            # Validate CORS security

            self.validate_cors()



            # Validate similarity search config

            self.validate_similarity_search()



            logger.info(" Configuration validation passed")



        except ValueError as e:

            logger.critical(f" Configuration validation failed: {e}")

            raise RuntimeError(f"Invalid configuration: {e}")



    def log_feature_flags(self) -> None:

        """Log feature flag status for debugging and rollout monitoring."""

        logger.info("=" * 80)

        logger.info("FEATURE FLAG STATUS")

        logger.info("=" * 80)



        embedding_mode = (

            "REAL (DeepInfra API)" if self.use_real_embeddings else "HASH (Phase 2)"

        )

        entity_extraction_mode = (

            "LLM (Phase 3)" if self.use_llm_entity_extraction else "REGEX (Phase 2)"

        )

        triplet_mode = (

            "ENABLED (LLM-based)" if self.use_triplet_extraction else "DISABLED"

        )



        logger.info(f"  use_real_embeddings: {embedding_mode}")

        logger.info(f"  use_llm_entity_extraction: {entity_extraction_mode}")

        logger.info(f"  use_triplet_extraction: {triplet_mode}")

        logger.info(f"  use_personal_memory: {self.use_personal_memory}")

        logger.info(

            f"  similarity_brute_force_threshold: {self.similarity_brute_force_threshold} chunks"

        )

        logger.info(f"  similarity_min_threshold: {self.similarity_min_threshold}")

        logger.info(f"  max_similar_per_chunk: {self.max_similar_per_chunk}")

        logger.info("=" * 80)



    class Config:

        env_file = ".env"

        env_file_encoding = "utf-8"

        case_sensitive = False

        extra = (

            "ignore"  # Pydantic v2: Ignore extra fields from .env (e.g., POSTGRES_URI)

        )

        # Load nested settings from environment

        # e.g., POSTGRES_USER, NEO4J_URI, JWT_SECRET_KEY





@lru_cache()

def get_settings() -> Settings:

    """

    Get cached settings instance (singleton pattern).



    Using @lru_cache ensures we only load and parse .env once.

    Performs configuration validation and logs feature flags.



    Raises:

        RuntimeError: If configuration validation fails



    Returns:

        Validated Settings instance (singleton)

    """

    settings_instance = Settings()



    # CRITICAL: Validate configuration at startup

    settings_instance.validate_configuration()



    # Log feature flags for debugging and monitoring

    settings_instance.log_feature_flags()



    return settings_instance





# For backward compatibility

settings = get_settings()

