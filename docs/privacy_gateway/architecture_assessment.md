# GSearchAI – Enterprise LLM Privacy Gateway: Architecture Assessment

**Document Status:** Initial Architecture Assessment (Read-Only Codebase Audit)  
**Target Module:** `app/modules/privacy_gateway/`  
**Constraint:** No source code, schema, dependency, or configuration edits have been made during this assessment.

---

## 1. Executive Summary

GSearchAI integrates external AI providers (primarily DeepInfra's OpenAI-compatible API, plus cloud OCR via `GdoczaiClient` and external web crawling via `GCrawl`) across multiple ingestion, retrieval, analytics, and conversational channels. While individual modules contain localized safeguards—most notably `PrivacyPolicyConfig` and `InstantPDFLangfuseConfig` masking in `app/modules/instant_pdf/`, and SQL security classifiers/stream sanitizers in `app/modules/database_knowledgebase/`—**there is no centralized outbound AI privacy boundary or unified PII/PHI/PCI/Indian-ID/secret masking layer**.

Key audit conclusions:
1. **Six uncoordinated outbound AI / external content channels** exist in the codebase (`DeepInfraLLMClient`, `EmbeddingGenerator`/`DeepInfraEmbeddingClient`, 10 direct `openai.AsyncOpenAI` call sites, LangChain `ChatOpenAI`, raw `httpx.AsyncClient` callers, and cloud OCR/crawling APIs).
2. **Existing multi-LLM gateway scaffolding is unused:** `app/core/multi_llm/` (`LLMGateway`, `LLMRouter`, `DeepInfraProvider`) defines request/response middleware pipelines, but zero production workflows route calls through it.
3. **Critical observability and logging leaks exist today:** `DeepInfraLLMClient` logs complete raw message arrays (`[RAW_PROMPT_DUMP]` at INFO level), while PostgreSQL analytics/chat/error tables and several INFO/DEBUG logs persist unsanitized user queries, chunks, and LLM outputs.
4. **Presidio / spaCy dependencies are absent** from `requirements.txt`, requiring careful dependency introduction, warm-up lifecycle integration, and fail-closed startup/runtime design.

---

## 2. Existing GSearchAI Architecture Overview

### 2.1 Application Entrypoint & Middleware Stack
- **FastAPI Entrypoint (`app/main.py`):**
  - Initializes database schema, Neo4j driver, pricing sync worker, sitemap monitors, KB backfill, data-source warmup, an embedding warmup probe loop (`keep_warm_embedding_model`), and Instant PDF reaper + Langfuse startup validation (`validate_instant_pdf_langfuse_startup()`) inside the FastAPI `lifespan`.
  - Dynamically discovers and mounts routers across `app/modules/*/routes.py` via `load_routers()`.
  - Middleware order in `app/main.py`: `LoggingMiddleware`, `ErrorHandlingMiddleware`, `TenantContextMiddleware`, `CORSMiddleware`, and `embed_cors_middleware`.
  - Global exception handlers forward exception context via `log_error_to_db` (`app/core/error_logger.py`) into `AppErrorLog`.
- **Middleware Behavior (`app/core/middleware.py`):**
  - `TenantContextMiddleware` resolves tenant identity for authenticated REST endpoints, explicitly bypassing WebSocket handshakes (`request.scope.get("type") == "websocket"`), `/api/v1/embed`, `/api/v1/analytics/internal`, OAuth callbacks, and `/api/v1/slack/*`.

### 2.2 Storage, Graph, Vector, Cache & Microservice Infrastructure
- **PostgreSQL & RLS (`app/core/database.py`, `migrations/env.py`, `alembic.ini`):**
  - Async SQLAlchemy engine (`asyncpg==0.31.0`), session helpers `get_db()`, `get_db_public()`, and `get_db_with_tenant()`.
  - Startup `init_db()` runs model imports, `Base.metadata.create_all`, inline `ALTER TABLE` compatibility DDL, `init_rls_policies()`, and `verify_rls_enabled()`.
  - **Critical RLS invariant:** `init_rls_policies()` and `verify_rls_enabled()` enforce hardcoded `tables_with_rls` and `required_tables` lists bound to PostgreSQL session variable `app.current_tenant`. Startup fails if RLS verification fails. Routes and integration fixtures targeting SQLite (`db.get_bind().dialect.name == "sqlite"`) conditionally skip `set_config('app.current_tenant', ...)`.
  - Alembic configuration (`alembic.ini`) points to `script_location = migrations`, with `migrations/env.py` importing ORM models for `Base.metadata`.
- **Neo4j Graph (`app/core/neo4j_repository.py`, `app/rdf/neo4j_writer.py`):** Stores `KnowledgeBase`, `Document`, `Section`, `Chunk`, `Person`, `Email`, `Thread`, and extracted entities/triplets scoped by `tenant_id`.
- **Redis & Background Workers (`redis==5.3.1`, `arq==0.28.0`):**
  - `app/worker/queue.py` runs ARQ workers for document ingestion (`app/modules/jobs/worker.py`), email processing (`email_processing.py`), batch embeddings (`embedding.py`), Gmail/Google Drive/OneDrive sync (`gmail_sync.py`, `google_drive_sync.py`, `onedrive_sync.py`), Neo4j graph updates (`graph_update.py`), structured DB record sync (`db_record_sync.py`), and DuckDB sync (`duckdb_sync.py`).
  - Redis also backs session pins (`_csv_session_store`, `_intent_session_store`) and embed widget WebSocket coordination (`app/modules/Embed/plugin_service_manager.py`).
- **Object Storage & Local Analytics:** S3 (`S3StorageService`) stores uploaded files and extracted text/markdown/HTML; DuckDB (`duckdb==1.5.5`) and Polars Parquet ingestion handle structured spreadsheets (`ParquetIngester`).
- **Standalone Memory Microservice (`app/memory/app/main.py`):** Runs separately (default `http://localhost:4917` / `memory-api:8001`), calling DeepInfra `/embeddings` and `/chat/completions` directly via `httpx` and posting token usage to `/api/v1/analytics/internal/log-tokens`.

### 2.3 Prompt Terminology vs. Actual Codebase Symbols
Verification against the repository confirmed the following exact module/symbol mappings (avoiding assumed names):
- **`ChatPipeline` does not exist.** Conversation and query orchestration is implemented by:
  - `ChatService` (`app/modules/chats/service.py`) -> memory augmentation -> `RAGService.generate_answer` / `RAGService.stream_rag_answer` (`app/modules/rag/service.py`)
  - Shared multi-channel RAG facade `execute_rag` (`app/modules/rag/service.py:3128`) used by REST, WebSocket, and Slack workers
  - Core retrieval pipeline `RAGPipeline` (`app/modules/rag/pipeline.py:239`) and LangGraph workflow (`app/modules/rag/graph/workflow.py`)
- **`ResponseChunk` does not exist.** Streaming chunks use:
  - `LoopEvent` (`app/modules/rag/events.py:4`: `type: Literal["token", "sources", "done", "error", "clarification_needed"]`)
  - Channel renderers `DashboardAdapter` and `EmbedAdapter` (`app/modules/rag/adapters.py`) inside `run_unified_rag_websocket_loop` (`app/modules/rag/websocket_core.py:68`)
  - Raw async text token yields from `DeepInfraLLMClient.stream_answer` and `InstantPDFQAEngine.stream_qa`
  - SSE streaming events via `DatabasePipelineEventSink` (`app/modules/database_knowledgebase/streaming/sink.py`) and `stream_database_query` (`app/modules/database_knowledgebase/streaming/streamer.py`)
  - Unused `StreamChunk` Pydantic model in `app/core/multi_llm/types.py:59`
- **Query Rewriting** exists in two separate modules:
  - `app/modules/rag/orchestrator/query_rewriter.py:12` (`QueryRewriter`, invoked in `RAGService.stream_rag_answer` at `app/modules/rag/service.py:788-790`)
  - `app/core/query_rewriter.py:8` (`QueryRewriter`, calling `get_llm_client()` at line 52)

---

## 3. Existing AI Provider Architecture

GSearchAI relies primarily on **DeepInfra** (`settings.deepinfra_api_url`, default OpenAI-compatible REST endpoint `https://api.deepinfra.com/v1/openai`) alongside **Gdocz (`gdocz-sdk==0.5.0`)** and **GCrawl (`https://gcrawlai.com/gc/...`)**. Model selection and fallbacks are configured in `app/core/config.py` via `Settings` (`model_embedding`, `model_intent`, `model_extraction`, `model_nl_to_cypher`, `model_reranker`, `model_memory`, `model_answer`, `model_vision`, `model_tabular`, `sql_generation_model`, `active_model()`).

However, outbound AI invocation is split across **six independent client mechanisms**:

| Channel | Implementation | Consumers | Central Governance Today |
|---|---|---|---|
| **1. Primary LLM Singleton** | `DeepInfraLLMClient` (`app/core/llm/deepinfra_llm.py`) | `RAGService`, `RAGPipeline`, `InstantPDFQAEngine`, `QueryAnalyzer`, `FastQueryAnalyzer`, `QueryRewriter`, `CypherGenerator`, `UnifiedExtractor`, `TripletExtractor`, `EntityExtractor`, `PDFExtractor`, `MemoryConsolidator`, DB KB (`enrichment`, `seed_query_memory`, `schema_doc`, `semantic_glossary`, `phase4_planner`, `sql_generator`) | Partial (`_log_usage_to_db` only; no PII gateway; logs `[RAW_PROMPT_DUMP]` at line 773) |
| **2. Embedding Clients** | `EmbeddingGenerator` (`app/core/embeddings.py`) -> `DeepInfraEmbeddingClient` / `DeepInfraEmbedder` (`app/core/llm/deepinfra.py`) | `RAGPipeline`, `RAGService`, `InstantPDFRetriever`, `PersonalMemoryService`, `OntologyResolver`, `kb_summary.py`, `worker/jobs/embedding.py`, DB KB indexers & resolvers, `main.py` keep-warm | None (in-memory `_query_cache`, raw snippet logging, no PII inspection) |
| **3. Direct `openai.AsyncOpenAI`** | Per-class `_get_client()` or inline instantiation (`openai==2.48.0`) | 7 files in `app/modules/database_knowledgebase/` + 3 files in `app/modules/NEW_DB/` | **Completely bypasses** `DeepInfraLLMClient` & `_log_usage_to_db` |
| **4. LangChain `ChatOpenAI`** | `langchain_openai.ChatOpenAI` (`langchain-openai==1.4.1`) | `PandasQueryEngine` (`app/modules/rag/pandas_engine.py:583,592`) | **Completely bypasses** `DeepInfraLLMClient` |
| **5. Raw `httpx.AsyncClient`** | Direct HTTP POSTs to DeepInfra `/chat/completions` & `/embeddings` | `LLMDecider.decide` (`database_knowledgebase/knowledge/retrieval/decider.py:122-124`), `app/memory/app/main.py:242,274`, `app/main.py:335-353` | **Completely bypasses** all application LLM wrappers |
| **6. Cloud Document / Web APIs** | `GdoczaiClient` (`gdocz-sdk`) & `GCrawl` REST API | `PDFExtractor._extract_gdocz` (`app/core/pdf_extractor.py:505`), `scraper_service.py`, `monitor_service.py`, `agents/routes.py` | Only gated inside `instant_pdf/config.py:PrivacyPolicyConfig`; un-gated in KB ingestion |
| **Orphaned Scaffolding** | `app/core/multi_llm/` (`LLMGateway`, `LLMRouter`, `DeepInfraProvider`, `TelemetryMiddleware`) | **Zero active callers** in `app/` (`pricing.py` only reads `multi_llm/config/models.yaml`) | Not wired into runtime |

---

## 4. Complete External AI Call Inventory

Every verified outbound external AI and cloud document/extraction call site discovered in the repository is cataloged below.

### 4.1 LLM Generation, Analysis, Extraction & Query Rewriting Call Sites

| Calling Module | Source File & Function / Method | AI Provider | Model / Service Type | Input Data | Streaming | Data Type | Current Telemetry / Logging |
|---|---|---|---|---|---|---|---|
| **Core LLM Gateway (Primary)** | `app/core/llm/deepinfra_llm.py` -> `DeepInfraLLMClient.generate`, `generate_cloud`, `generate_with_usage`, `generate_answer`, `stream_answer` | DeepInfra | `model_answer`, `model_intent`, `model_extraction`, `model_memory`, etc. + fallbacks | System prompts, user queries, chat history, retrieved chunks, SQL rows, OCR markdown | `stream_answer`: **Yes**; others: No | Text / JSON / Markdown / Structured context | Logs **`[RAW_PROMPT_DUMP]`** full JSON messages (line 773) & `full_text[:200]` (line 872); DB `LLMStageUsageLog.query_preview=query[:400]` (line 1492) |
| **Core Query Rewriter** | `app/core/query_rewriter.py` -> `QueryRewriter` (calls `get_llm_client()` line 52) | DeepInfra (`DeepInfraLLMClient`) | Intent / rewrite model | Raw user query + conversation history | No | Text | Standard Python logging + `DeepInfraLLMClient` logs |
| **RAG Query Rewriter** | `app/modules/rag/orchestrator/query_rewriter.py` -> `QueryRewriter.rewrite` | DeepInfra (`DeepInfraLLMClient`) | `model_intent` | `current_query`, `chat_history`, `last_intent_context` | No | Text | Line 74 logs rewritten query text at INFO level |
| **RAG Query Analyzers** | `app/modules/rag/orchestrator/fast_query_analyzer.py` & `query_analyzer.py` -> `analyze_query` | DeepInfra (`DeepInfraLLMClient`) | `model_intent` | User query, KB context, chat history | No | Text | `DeepInfraLLMClient` logs / `LLMStageUsageLog` |
| **RAG Query Router** | `app/modules/rag/query_router.py` -> routing classification | DeepInfra (`DeepInfraLLMClient`) | `model_intent` | User query, KB metadata | No | Text | Standard Python logging |
| **RAG Service & Generation** | `app/modules/rag/service.py` -> `generate_answer`, `stream_rag_answer`, `_generate_answer_llm`, `execute_rag`; `app/modules/rag/graph/nodes/generation_node.py` | DeepInfra (`DeepInfraLLMClient`) | `model_answer` / `model_intent` | User query, chat history, episodic memory, retrieved RAG/Graph/SQL chunks | `stream_rag_answer`: **Yes**; `generate_answer`: No | Text + Markdown + Structured evidence | `rag/service.py:1891` logs complete generated answer (`[RAG_STREAM_COMPLETE]`); `AnalyticsQueryLog.query` stores raw query |
| **RAG Tabular Engine** | `app/modules/rag/pandas_engine.py` -> `PandasQueryEngine.__init__`, `execute_query`, `_synthesize_analytical_response` (`lines 583, 592, 676`) | DeepInfra via **LangChain `ChatOpenAI`** | `model_tabular` + fallback | User analytical query, DataFrame column headers/samples, computed rows | No | Structured/Tabular + Text | Bypasses `DeepInfraLLMClient` usage DB logging |
| **Graph Cypher Generation** | `app/core/llm/cypher_generator.py` -> `CypherGenerator.generate` (called in `rag/pipeline.py:809`) | DeepInfra (`DeepInfraLLMClient`) | `model_nl_to_cypher` | User query, Neo4j schema, few-shot examples | No | Text -> Cypher | `DeepInfraLLMClient` logs |
| **Instant PDF QA** | `app/modules/instant_pdf/intelligence/qa_engine.py` -> `InstantPDFQAEngine` (`qa_query` / `stream_qa`) & `app/modules/instant_pdf/orchestrator.py` | DeepInfra (`DeepInfraLLMClient`) | `model_answer` | Ephemeral PDF chunks, page citations, user query, optional history | **Yes** (`stream_qa`) & No | Documents / PDF extracted text | `InstantPDFTraceSession` (Langfuse) with `make_langfuse_mask` (secret-only scrubbing; `redact_content=False` by default) |
| **Ingestion Extractors** | `app/core/entity_extraction.py` -> `EntityExtractor`; `app/modules/tripets/extractor.py` -> `TripletExtractor`; `app/core/unified_extractor.py` & `app/core/llm/unified_extractor.py` -> `UnifiedExtractor`; `app/core/schema_detector.py` -> `SchemaDetector` | DeepInfra (`DeepInfraLLMClient`) | `model_extraction` | Uploaded PDF/DOCX/Email/URL chunks, chat turns (`ChatKnowledgeService.sync_turn_to_graph`) | No | Text / Entities / RDF Triplets | `unified_extractor.py` logs raw LLM response; `DeepInfraLLMClient` logs |
| **Graph Cleanup** | `app/core/graph_cleanup.py` -> `self.llm_client.generate` (`lines 650-730`) | DeepInfra (`DeepInfraLLMClient`) | `model_extraction` | Entity names & graph neighborhood text | No | Graph entity text | Logs raw LLM response on parse failure (`line 708`) |
| **PDF Post-Processing LLM** | `app/core/pdf_extractor.py` -> `_repair_markdown_with_llm`, `_reconstruct_text_to_markdown_with_llm`, `_repair_html_with_llm`, `extract_structured_entities` (`lines 373, 417, 1078, 1248, 1302`) | DeepInfra (`DeepInfraLLMClient`) | `model_extraction` | Full document markdown/text/HTML segments (up to 6,000 chars/segment) | No | Document text / HTML / JSON | Line 1078 `print(f"RAW LLM RESPONSE: {response}")` to stdout |
| **Memory Consolidation & Microservice** | `app/core/memory/consolidation.py` -> `MemoryConsolidator`; `app/memory/app/main.py` -> `run_llm_completion` (`line 274`) | DeepInfra (`DeepInfraLLMClient` & **raw `httpx`**) | `model_memory` | User messages, assistant answers, episodic facts | No | Text | Memory API posts query telemetry to `/api/v1/analytics/internal/log-tokens` |
| **DB KB: Grounded SQL Gen** | `app/modules/database_knowledgebase/sql_generator/grounded_generator.py` -> `GroundedSQLGenerator.generate_sql` (`line 23`) | DeepInfra via **direct `AsyncOpenAI`** | `sql_generation_model` | User query, schema markdown, sample values, resolved entities | No | Structured schema + Text -> SQL | Logs `[GroundedSQLGenerator] Generated SQL: ...`; bypasses `DeepInfraLLMClient` |
| **DB KB: Query Enricher** | `app/modules/database_knowledgebase/sql_generator/query_enricher.py` -> `QueryEnricher.generate_3_rephrasings` (`line 93`) | DeepInfra via **direct `AsyncOpenAI`** | LLM chat completion | Informal user question & schema metadata | No | Text | Logs rephrased questions at INFO level (`line 230`) |
| **DB KB: Grounded Synthesizer** | `app/modules/database_knowledgebase/answering/grounded_synthesizer.py` -> `GroundedAnswerSynthesizer.synthesize_answer` (`line 26`) | DeepInfra via **direct `AsyncOpenAI`** | Answer synthesis model | User query, executed SQL query & returned DB rows | No | Structured DB rows -> Text | Bypasses `DeepInfraLLMClient` & PII inspection |
| **DB KB: Schema / Value Drafters** | `app/modules/database_knowledgebase/resolution/drafter.py` (`ColumnDescriptionDrafter`, `line 130`) & `resolution/value_indexer.py` (`line 318`) | DeepInfra via **direct `AsyncOpenAI`** | LLM chat completion | Table/column names, **distinct database sample values** | No | Structured metadata + cell values | Bypasses `DeepInfraLLMClient` |
| **DB KB: Hybrid Router & Structured SQL** | `app/modules/database_knowledgebase/structured_records/hybrid_orchestrator.py` (`line 198`) & `structured_knowledge_service.py` (`line 729`) | DeepInfra via **direct `AsyncOpenAI`** | Routing / SQL model | User query, chat history, ticket/structured record schemas | No | Structured / Text | Bypasses `DeepInfraLLMClient` |
| **NEW_DB Module** | `app/modules/NEW_DB/{doc_generator.py:24, sql_generator.py:23, synthesizer.py:23}` | DeepInfra via **direct `AsyncOpenAI`** | Chat completion models | DB schema, user query, DB result rows | No | Schema + Structured rows -> Text/SQL | Bypasses `DeepInfraLLMClient` |
| **DB KB: Knowledge Decider** | `app/modules/database_knowledgebase/knowledge/retrieval/decider.py` -> `LLMDecider.decide` (`lines 122-124`) | DeepInfra via **raw `httpx.AsyncClient`** | Chat completion endpoint | User question + KB routing context | No | Text | Bypasses all LLM clients & telemetry |
| **DB KB: Standard `DeepInfraLLMClient` Users** | `knowledge/jobs/{enrichment.py:769,949, seed_query_memory.py:178}`, `schema_doc/{examples.py:177, explainer.py:181}`, `semantic_glossary/enrichment.py:192`, `planning/phase4_planner.py:455`, `sql_generator/{generator.py:461, repair.py:300}`, `answering/generator.py` | DeepInfra (`DeepInfraLLMClient`) | `model_extraction` / answer model | Schema catalog, SQL errors, sample queries, table descriptions | No | Schema / SQL / Query | `examples.py`/`explainer.py` log table names to `AnalyticsRepository.log_usage`; `DeepInfraLLMClient` logs raw dumps |

### 4.2 Embedding & Reranker Call Sites

| Calling Module | Source File & Function / Method | AI Provider | Model / Service Type | Input Data | Streaming | Data Type | Current Telemetry / Logging |
|---|---|---|---|---|---|---|---|
| **Core Embedding Client** | `app/core/embeddings.py` -> `EmbeddingGenerator` & `app/core/llm/deepinfra.py` -> `DeepInfraEmbeddingClient`, `DeepInfraEmbedder` | DeepInfra | `model_embedding` (`/embeddings` API) | Document chunks, user queries, KB summaries, email bodies, Outlook msgs, DB schema docs, DB row values (`role='name'`), glossary terms | No | Text -> Vector embeddings | `deepinfra.py` logs `text[:50]` & `snippet=text[:80]!r` (plaintext chunk leak) |
| **App Startup Keep-Warm** | `app/main.py` -> `keep_warm_embedding_model` (`lines 335-353`) | DeepInfra via **raw `httpx`** | `model_embedding` | Static dummy probe string | No | Synthetic text | Startup debug logging |
| **RAG Query & Ingestion Embeddings** | `rag/pipeline.py`, `rag/service.py:2460`, `rag/orchestrator/fast_query_analyzer.py`, `knowledge_bases/service.py`, `kb_summary.py`, `worker/jobs/embedding.py`, `memory/personalization.py`, `ontology_resolver.py` | DeepInfra (`EmbeddingGenerator` / `DeepInfraEmbeddingClient`) | `model_embedding` | Queries, document chunks, KB summaries, Outlook/Gmail chunks, entity names, personal memories | No | Text / Embeddings | Upstream callers log raw snippets; vectors stored in PG `pgvector` & Neo4j |
| **Standalone Memory Embeddings** | `app/memory/app/main.py` -> `get_embedding` (`line 242`) | DeepInfra via **raw `httpx`** | `model_embedding` | Conversation turn / memory lookup text | No | Text / Embeddings | Posts telemetry to `/api/v1/analytics/internal/log-tokens` |
| **Instant PDF Embeddings** | `app/modules/instant_pdf/intelligence/retriever.py` (`PrivacyPolicyConfig.allow_external_embeddings` gated) | DeepInfra (`EmbeddingGenerator`) | `model_embedding` | Ephemeral PDF chunks & user query | No | Document / Text / Embeddings | Traced under `InstantPDFTraceSession` |
| **DB KB Embeddings** | `knowledge/jobs/{schema_indexer.py, seed_query_memory.py, value_indexer.py}`, `schema_doc/embedder.py`, `semantic_glossary/enrichment.py`, `planning/schema_entity_resolver.py`, `resolution/{indexer.py, resolver.py, value_indexer.py, value_resolver.py}` | DeepInfra (`EmbeddingGenerator`) | `model_embedding` | Schema metadata, question pairs, glossary items, **actual DB column cell values** (`value_indexer.py`) | No | Structured DB values / Schema | Unencrypted vectors & labels in DB tables |
| **RAG Chunk Reranker** | `app/modules/rag/pipeline.py:1543`, `rag/graph/nodes/rerank_node.py:31` -> `DeepInfraLLMClient.rerank_documents` | DeepInfra | `model_reranker` (`/inference/{model}` + fallback) | Original user query + candidate retrieved document chunks | No | Rerank scores + raw chunk text | `rag/pipeline.py:1573` logs `[RERANKER_DEBUG] ... snippet={repr(chunk.text[:60])}` at INFO! |
| **Instant PDF Reranker** | `app/modules/instant_pdf/intelligence/reranker.py` -> `DeepInfraLLMClient.rerank_documents` | DeepInfra | `model_reranker` (`PrivacyPolicyConfig.allow_external_reranking` gated) | Ephemeral PDF chunks + query | No | Rerank scores | `InstantPDFTraceSession` |

### 4.3 External Document OCR, Vision & Web Crawling Services

| Calling Module | Source File & Function / Method | AI / External Provider | Service Type | Input Data | Streaming | Data Type | Current Telemetry / Logging |
|---|---|---|---|---|---|---|---|
| **Cloud PDF Conversion / OCR** | `app/core/pdf_extractor.py:505-513` -> `PDFExtractor._extract_gdocz` (used by `jobs/worker.py`, `knowledge_bases/routes.py`, `knowledge_bases/service.py`) | **Gdocz Cloud (`GdoczaiClient`)** | External PDF-to-Markdown/HTML SaaS OCR | Raw uploaded **PDF bytes** (unmasked) | No | Binary PDF documents | Local file metadata logs |
| **Vision OCR Fallback** | `app/core/pdf_extractor.py:846` & `instant_pdf/extractors/ocr_engine.py:49` -> `DeepInfraLLMClient.vision_ocr` | DeepInfra | `model_vision` | Rendered page PNG/JPEG images (contains unmasked sensitive scans, payslips, IDs, medical reports) | No | Images | Standard error logging (note: `ocr_engine.py:49` has a parameter mismatch bug with `vision_ocr`) |
| **External Web Crawling** | `app/modules/knowledge_bases/services/{scraper_service.py, monitor_service.py}`, `app/modules/agents/routes.py` | **GCrawl (`https://gcrawlai.com/gc/...`)** | Managed web scraping & sitemap monitoring SaaS | Target tenant URLs & sitemap endpoints | No | Web URLs / HTML / Markdown | Response text logged on HTTP errors |

---

## 5. Sensitive Data Flow Inventory

1. **Conversational & RAG Query Flow (Dashboard WS, REST `/api/v1/rag/query`, `/api/v1/chats/*`, Slack `/api/v1/slack/events`):**
   - Raw user prompt enters `ChatService`, `execute_rag`, `run_unified_rag_websocket_loop`, or Slack worker -> optionally augmented with DB `ChatMessage` history and `PersonalMemory` (`memory-api`) -> sent unmasked to `QueryRewriter`, `FastQueryAnalyzer`, `EmbeddingGenerator`, `DeepInfraLLMClient.rerank_documents`, and `DeepInfraLLMClient.stream_answer`/`generate_answer` alongside retrieved Neo4j/Postgres chunks and DB rows.
   - Outputs flow back as streamed tokens (`DashboardAdapter` raw text / `EmbedAdapter` JSON deltas), final persisted `ChatMessage.content` rows, `ChatKnowledgeService.sync_turn_to_graph` (feeding chat turns into `TripletExtractor` and Neo4j!), and `AnalyticsQueryLog`/`LLMStageUsageLog` records.
2. **Instant PDF Flow (`app/modules/instant_pdf/`):**
   - Ephemeral PDF uploaded to `/api/v1/instant-pdf/upload` -> extracted locally (`processing/manager.py`, `ocr_engine.py` -> optional `vision_ocr`) -> chunked with page/character bounding/offset metadata -> optional external embeddings/reranking -> QA prompt sent via `InstantPDFQAEngine` to `DeepInfraLLMClient` -> streamed via `ConversationPDFAdapter` into `run_unified_rag_websocket_loop` -> highlighting rendered via `/{doc_id}/highlighted-preview` & `/highlight`.
   - **Privacy observation:** While `PrivacyPolicyConfig` enforces `strict_local_only` / ephemeral toggles, **when external AI calls ARE permitted, raw unmasked PDF text (e.g., Aadhaar, salary, medical records) leaves GSearchAI**.
3. **Document, Email, Drive & OneDrive Ingestion Flow (`knowledge_bases/`, `jobs/worker.py`, `connectors/`, `worker/jobs/`):**
   - Gmail, Outlook, Google Drive, OneDrive, and direct PDF/DOCX/XLSX uploads are extracted (via `GdoczaiClient` SaaS or native parsers) -> repaired by DeepInfra LLM -> chunked -> entity/triplet extracted via DeepInfra (`UnifiedExtractor`, `TripletExtractor`, `EntityExtractor`) -> embedded via DeepInfra (`EmbeddingGenerator`, `worker/jobs/embedding.py`) -> persisted in Postgres `DocumentChunk`, S3 parsed content, and Neo4j `Chunk`/`Person`/`Email` nodes.
   - **Leakage:** Sensitive records enter S3, Postgres, Neo4j, and external AI APIs unredacted, with `Person` sender nodes and `Chunk.text` copied verbatim into Neo4j (`worker/jobs/graph_update.py`).
4. **Database Knowledgebase & `NEW_DB` Flow:**
   - Connects to tenant databases -> profiles schemas & indexes distinct column values (`value_indexer.py`, sending raw row values like names/IDs/categories to `EmbeddingGenerator` & direct `AsyncOpenAI`) -> generates schema cheat sheets & SQL queries via `DeepInfraLLMClient` and direct `AsyncOpenAI` -> executes read-only SQL -> sends raw DB query result rows to `GroundedAnswerSynthesizer` (direct `AsyncOpenAI`) -> streams via `stream_database_query` SSE endpoint.
   - **Quarantine gap:** Existing `is_quarantined_column` (`semantic_glossary/enrichment.py`) & `sensitivity.py` rely only on column name/static schema heuristics, NOT content-level PII/secret detection inside text columns, comments, or query literals.
5. **Website Embedded Agent (`app/modules/Embed/routes.py`):**
   - Public widget visitors authenticate via signed visitor tokens (`vtoken`) and stream over `/api/v1/embed/chats/{agent_id}/ws` (`EmbedAdapter`) or HTTP `StreamingResponse` (`Embed/routes.py:1149,1624`). Anonymous end-users frequently paste emails, phone numbers, Aadhaar/PAN, card details, and order/ticket IDs directly into chat.
6. **Observability, Audit & Error Telemetry Flow:**
   - **Plaintext dumps in logs:** `app/core/llm/deepinfra_llm.py:773` logs `[RAW_PROMPT_DUMP]` with the full prompt message list at `INFO`; line 872 logs `full_text[:200]`; `rag/service.py:1891` logs the complete generated answer; `rag/pipeline.py:1573` logs chunk snippets; `pdf_extractor.py:1078` prints `RAW LLM RESPONSE` to stdout; `deepinfra.py` logs embedding input snippets (`[:50]`/`[:80]`).
   - **Plaintext DB persistence:** `AnalyticsQueryLog.query`, `LLMStageUsageLog.query_preview` (up to 400–500 chars), `ChatMessage.content`, and `AppErrorLog` (note: `app_error_logs` is NOT in `tables_with_rls` in `app/core/database.py`).
   - **Langfuse (`app/modules/instant_pdf/observability/sanitization.py`):** Only masks secret keys/JWTs/DSNs (`scrub_secrets`), not PII/PHI/Indian Gov IDs, and `redact_content` defaults to `False`.

---

## 6. Existing Security Mechanisms (To Reuse & Extend)

| Security Capability | Existing Implementation | Assessment for Privacy Gateway Reuse |
|---|---|---|
| **Tenant Row-Level Security (RLS)** | `app/core/database.py` (`init_rls_policies`, `verify_rls_enabled`, `get_db_with_tenant`, session var `app.current_tenant`) | **Reuse directly.** All 9 proposed `privacy_*` tables (tenant-scoped ones) MUST follow `tenant_id` RLS patterns and be registered in `tables_with_rls` and `required_tables`. |
| **Auth & Ownership Validation** | `app/core/security.py` (JWT access/refresh + `TokenBlacklist`, signed visitor `vtoken`), `app/core/middleware.py` (`TenantContextMiddleware`), `app/modules/auth/models.py` (`User.is_admin`, `Tenant`, `APIKey`), `AgentRepository` / `KnowledgeBaseRepository` | **Reuse + extend.** Existing RBAC only differentiates `User.is_admin` (`"admin"` vs `"user"`, with `app/modules/superadmin/` empty). Privacy Gateway policy engine can consume `(tenant_id, user_id, role, agent_id, visitor_id)` immediately while allowing finer roles later. |
| **Authenticated Encryption** | `app/modules/connectors/slack/security.py` (AES-256-GCM + HKDF-SHA256); `database_knowledgebase/security/secrets.py` & `knowledge_bases/security/secrets.py` (Fernet) | **Reuse AES-256-GCM + HKDF pattern** from `slack/security.py`, upgraded with envelope encryption (per-tenant/session DEK wrapped by a dedicated KEK env var with `key_version`), rather than `database_knowledgebase`'s `jwt_secret_key` SHA-256 derivation (which couples JWT signing to encryption at rest). |
| **Module Privacy & Security Policies** | `app/modules/instant_pdf/config.py` (`PrivacyPolicyConfig`); `database_knowledgebase/security/{security_classifier,sanitizer,boundary}.py`, `knowledge/sensitivity.py`, `schema_doc/sensitivity.py`, `streaming/sanitizer.py` | **Integrate & elevate.** Honor `PrivacyPolicyConfig` (e.g., `strict_local_only`, `allow_external_embeddings`, `allow_external_reranking`, `allow_vision_ocr_fallback`) and DB KB column sensitivity classifiers as inputs to the deterministic `PrivacyContext` and Policy Decision Engine. |
| **Langfuse Sanitization Adapter** | `app/modules/instant_pdf/observability/{sanitization,config,tracing,client}.py` (`make_langfuse_mask`, `scrub_secrets`, `sanitize_text_for_trace`) | **Extend in Phase 6** into a centralized telemetry sanitizer covering all modules while preserving `InstantPDFLangfuseConfig` & `InstantPDFTraceSession` contracts. |

---

## 7. Target Architecture & Integration Points

The centralized security boundary will live in `app/modules/privacy_gateway/` with three strictly decoupled layers plus universal outbound enforcement:

1. **Detection Layer (`detection/`):** Hybrid local-only detection pipeline combining **Microsoft Presidio** (`AnalyzerEngine` with spaCy NER), **high-precision validated Regex recognizers** (with mathematical/checksum validation such as Verhoeff for Aadhaar, Luhn for payment cards, PAN/GSTIN/IFSC structural checks, passport/DL, UPI, Indian `+91` phones), **entropy + pattern secret detectors** (passwords, JWTs, API keys, OAuth tokens, DB URIs, PEM private keys, cloud credentials), **context-aware boosters** (e.g., keyword windows for diagnosis/salary/patient/account number), and **tenant custom entity definitions** with overlap resolution (longest-span / highest-priority-rule / highest-confidence merge).
2. **Policy Decision Engine (`policy/`):** Deterministic, non-LLM evaluation combining immutable global security mandates (secrets/credentials -> mandatory `REDACT`/`BLOCK`; cross-tenant/mandatory compliance cannot be relaxed) -> organization/tenant settings -> agent/provider/source/purpose rules -> user/role authorization -> returning per-entity `PolicyAction` (`ALLOW`, `MASK`, `REDACT`, `TOKENIZE`, `GENERALIZE`, `BLOCK`, `REQUIRE_APPROVAL`).
3. **Enforcement & Mapping Layer (`enforcement/`, `mapping/`):**
   - **Transformations:** Reversible collision-resistant placeholders (syntax chosen cleanly to avoid collision — e.g. `[[PII:PERSON_001]]` or `<PGW_PERSON_001>` configurable/compatible with `<PERSON_001>` without clashing with `[Page X]`, `[Source: ...]`, or `__IMG_BASE64_PLACEHOLDER_N__`), irreversible `[REDACTED]` for secrets, HMAC/keyed scoped deterministic tokens (`<CUSTOMER_TOKEN_A82F>`) partitioned strictly by `(tenant_id, token_namespace)`, and category-preserving generalization.
   - **Protected Mapping Storage (`mapping/`):** Request-scoped in-memory store for ephemeral turns + encrypted PostgreSQL session/entry repository (`privacy_mapping_sessions`, `privacy_mapping_entries`) using envelope encryption, TTL expiration, ownership verification `(tenant_id, user_id, agent_id, session_id)`, and `PRIVACY_UNMASK` authorization gate.
   - **Universal AI Provider Boundary (`gateway/`):** Single mandatory egress gateway wrapping LLM generation, query rewriting, embeddings, rerankers, vision OCR, external crawlers/tools (`GdoczaiClient`, `GCrawl`), and consolidating direct `AsyncOpenAI` / `ChatOpenAI` / raw `httpx` callers under governed provider adapters. Inspects **complete serialized outbound payloads** (system prompt + history + retrieved chunks + SQL rows + tool outputs), never just the initial user prompt.
   - **Response & Streaming Protection (`streaming/`):** Stateful incremental token buffer capable of detecting placeholders split across chunks (e.g., `<PER` + `SON_001>`), validating unauthorized/hallucinated placeholders, scanning LLM outputs for newly leaked/reproduced PII or secrets, enforcing per-entity selective unmasking vs. full-buffer hold for high-risk responses, and failing closed on cancellation/expiry/policy violation.

### Primary Integration Points
- **Universal Provider Boundary (Phase 3):** `DeepInfraLLMClient` (`app/core/llm/deepinfra_llm.py`), `EmbeddingGenerator` & `DeepInfraEmbeddingClient` (`app/core/embeddings.py`, `app/core/llm/deepinfra.py`), 10 direct `AsyncOpenAI` call sites (`database_knowledgebase/*`, `NEW_DB/*`), `PandasQueryEngine` (`rag/pandas_engine.py`), `LLMDecider` (`database_knowledgebase/knowledge/retrieval/decider.py`), `app/memory/app/main.py`, `PDFExtractor._extract_gdocz`, and `scraper_service.py` / `monitor_service.py`.
- **Module Context Injectors (Phase 4):** `ChatService`, `execute_rag`, `RAGService`, `RAGPipeline`, `InstantPDFOrchestrator` / `InstantPDFQAEngine` / `ConversationPDFAdapter`, `DatabaseKnowledgebaseService` / `UnifiedHybridExecutionService`, `Embed/routes.py`, Slack worker, ingestion workers (`jobs/worker.py`, `worker/jobs/{email_processing,embedding}.py`).
- **Streaming & Output Guards (Phase 5):** `DeepInfraLLMClient.stream_answer`, `InstantPDFQAEngine.stream_qa`, `run_unified_rag_websocket_loop` (`DashboardAdapter`, `EmbedAdapter`), `stream_database_query`, `Embed/routes.py` HTTP `StreamingResponse`.
- **Observability & Admin (Phase 6):** `app/core/logging.py`, `app/core/error_logger.py`, `deepinfra_llm.py` logging & `_log_usage_to_db`, `rag/service.py` / `pipeline.py` logging & `AnalyticsQueryLog`, `app/modules/instant_pdf/observability/sanitization.py`, plus tenant/admin API routes under `app/modules/privacy_gateway/routes.py`.

---

## 8. Potential Compatibility Issues

1. **Placeholder vs. Existing Bracket/Token Markers:**
   - Existing code uses `[Source: ...]`, `[Page X]`, `INC-123` / `SR-456` ticket citations (`rag/service.py:2729`), `__IMG_BASE64_PLACEHOLDER_N__` (`pdf_extractor.py`), and `NumericValidator` (`rag/orchestrator/validator.py`).
   - *Mitigation:* Design placeholder delimiters so they cannot match ticket regexes, Markdown image markers, or `NumericValidator` numeric checks, or integrate `PrivacyGateway` placeholder awareness directly with `NumericValidator` and `enrich_chunk_citations`.
2. **Instant PDF Highlighting & Source Citation Offset Preservation:**
   - `instant_pdf/intelligence/evidence.py`, `instant_pdf/routes.py` (`/highlighted-preview`, `/highlight`), and `rag/citation_utils.py:enrich_chunk_citations` match quoted substrings and coordinates against original PDF text.
   - *Mitigation:* Keep local `EphemeralDocumentContext` chunks & page coordinates unmutated locally; run Privacy Gateway detection/masking strictly on the derived outbound payload while preserving `(doc_id, page_number, chunk_id)` lineage and selectively unmasking authorized references before highlight/citation matching.
3. **Structured Querying (`NL-to-SQL`, `PandasQueryEngine`, `CypherGenerator`):**
   - Masking database filter literals in a user question (e.g., `"Show salary for Arun Kumar"` -> `"Show salary for <PERSON_001>"`) will produce invalid SQL (`WHERE name = '<PERSON_001>'`) unless the DB query execution boundary safely resolves authorized query-parameter bindings or policy rules mark internal authorized lookup predicates appropriately.
   - *Mitigation:* Parameterize/bind authorized filter placeholders strictly locally before read-only DB execution (never sending raw row values back unmasked to the external synthesizer LLM!), and enforce column-level quarantine before schema indexing/value indexing embeddings are created.
4. **Embedding & Vector Retrieval Semantics:**
   - Document chunks embedded during ingestion vs. user queries embedded at search time must share a consistent transformation space. Masking `"Arun Kumar"` to `<PERSON_001>` in Chunk A vs `<PERSON_007>` in a later query degrades exact-name vector matching.
   - *Mitigation:* Support policy-controlled **deterministic tenant-scoped tokenization** (where vector search on names/IDs is authorized and needed), **local/on-prem embedding policy enforcement** for high-sensitivity corpora (matching `PrivacyPolicyConfig.allow_external_embeddings=False`), or semantic generalization + local keyword/entity index lookup prior to external embedding.
5. **Pre-existing Codebase Bugs Requiring Defensive Handling:**
   - `instant_pdf/extractors/ocr_engine.py:49`: calls `vision_ocr(image_base64=..., prompt=...)` vs actual signature `vision_ocr(image_bytes, ...)`.
   - `instant_pdf/intelligence/reranker.py:96`: reads `"index"` instead of `DeepInfraLLMClient.rerank_documents`'s `"original_index"`.
   - `database_knowledgebase/retrieval/phase2_retriever.py:11`: imports non-existent `app.core.llm.llm_service.UnifiedLLMService`.
   - `app/core/adaptive_chunker.py:1023`: calls non-existent `llm_client.complete(...)`.
6. **Startup RLS & Test Environment Compatibility:**
   - `app/core/database.py:verify_rls_enabled()` aborts startup if any new table is missing RLS or missing from expected registries. Meanwhile, SQLite-backed unit tests must remain runnable via existing SQLite dialect guards and Alembic-safe migrations.
7. **Multi-Worker & Standalone Memory Service Boundary:**
   - ARQ workers run in separate processes and `app/memory/app/main.py` runs as a separate service; both must share the Privacy Gateway policy/mapping/enforcement package (or call internal gateway endpoints / PostgreSQL mapping store) so worker ingestion and memory retrieval never bypass privacy controls.

---

## 9. Risks and Architectural Gaps

| Risk / Gap | Severity | Evidence in Codebase |
|---|---|---|
| **Direct SDK / HTTP Bypass Vectors** | **Critical** | 10 direct `AsyncOpenAI` call sites, LangChain `ChatOpenAI` in `pandas_engine.py`, raw `httpx` in `decider.py` & `app/memory/app/main.py`, and un-gated `GdoczaiClient` / `GCrawl` calls. |
| **Plaintext Prompt & Output Logging** | **Critical** | `[RAW_PROMPT_DUMP]` full JSON payload in `deepinfra_llm.py:773`; `[RAG_STREAM_COMPLETE]` full answer in `rag/service.py:1891`; stdout `RAW LLM RESPONSE` in `pdf_extractor.py:1078`; embedding/rerank snippets in `deepinfra.py` & `rag/pipeline.py:1573`. |
| **Unsanitized DB Telemetry & Error Tables** | **High** | `LLMStageUsageLog.query_preview`, `AnalyticsQueryLog.query`, `ChatMessage.content`, and `AppErrorLog` (not protected by `tables_with_rls`) persist raw sensitive queries/traces. |
| **Unprotected RAG Ingestion & Knowledge Flywheel** | **High** | Document extraction, chunk embeddings, `TripletExtractor`, Neo4j `Person`/`Email` graph nodes, and `ChatKnowledgeService` persist/transmit unmasked PII/secrets externally. |
| **Missing NLP/Presidio Dependencies** | **High** | `requirements.txt` lacks `presidio-analyzer`, `presidio-anonymizer`, and `spacy` models; naive regex alone yields high false negatives on person names, addresses, and PHI. |
| **Weak Credential Derivation in DB KB** | **High** | `database_knowledgebase/security/secrets.py` derives Fernet key from `jwt_secret_key` without HKDF separation or key versioning (unlike `connectors/slack/security.py`). |
| **Coarse RBAC Granularity** | **Medium** | `User.is_admin` is boolean; `app/modules/superadmin/` is empty. Fine-grained compliance officer vs. agent builder vs. end-user restoration policies require clean role/scope extension. |
| **Public Embed & Bypassed Middleware Paths** | **Medium** | `/api/v1/embed` and WebSockets bypass `TenantContextMiddleware`, handling unauthenticated visitor traffic with higher PII exposure risk. |
| **Egress Control Absent at Transport Level** | **Medium** | Any module importing `httpx`/`openai` can reach external AI endpoints unless guarded by outbound interceptor tests, CI static checks, and network/SDK wrappers. |

---

## 10. Recommended Implementation Sequence

Implement strictly in **seven sequential phases**, verifying each gate before advancing:

1. **Phase 1 – Privacy Gateway Foundation:** Establish `app/modules/privacy_gateway/` typed contracts, local Presidio + spaCy + Regex (Indian IDs, financial, PHI, enterprise) + secret detection, entity registry, confidence/overlap resolution, request-scoped placeholder masking, irreversible redaction, and unit tests.
2. **Phase 2 – Policy Engine & Secure Mapping:** Implement deterministic Policy Decision Engine (`ALLOW`, `MASK`, `REDACT`, `TOKENIZE`, `GENERALIZE`, `BLOCK`, `REQUIRE_APPROVAL`), Alembic migration for the 9 `privacy_*` tables + PostgreSQL RLS registration in `app/core/database.py`, HKDF + AES-256-GCM envelope encryption, scoped tokenization, TTL, and authorized restoration gates.
3. **Phase 3 – Universal AI Provider Integration:** Build centralized LLM, Embedding, Reranker, Query Rewriter, Vision/OCR, and External Tool adapters; migrate `DeepInfraLLMClient`, `EmbeddingGenerator`/`DeepInfraEmbeddingClient`, all 10 `AsyncOpenAI` call sites, `ChatOpenAI`, and raw `httpx` callers behind the mandatory boundary; add static & runtime bypass detection/prevention.
4. **Phase 4 – GSearchAI Module Integration:** Wire `PrivacyContext` and provenance/policy enforcement into Conversation/Chats, Instant PDF (preserving offsets/highlighting and `PrivacyPolicyConfig`), RAG/GraphRAG + Ingestion/ARQ workers, Database Knowledgebase + `NEW_DB` (supporting parameterized local execution and column quarantine), Website Embedded Agent, Slack/Drive/OneDrive/Gmail connectors, and `app/memory/app/main.py`.
5. **Phase 5 – Response Inspection & Streaming Protection:** Add outbound response PII/secret rescanning, hallucinated/cross-tenant placeholder validation, controlled selective unmasking, and stateful cross-chunk streaming buffer wrapping `DashboardAdapter`, `EmbedAdapter`, `stream_answer`, `stream_qa`, and DB KB SSE streams with fail-closed cancellation/expiry handling.
6. **Phase 6 – Observability & Admin Configuration:** Remove `[RAW_PROMPT_DUMP]` and raw snippet logs; deploy centralized privacy-safe telemetry across logs, `ErrorHandlingMiddleware`, `LLMStageUsageLog`, `AnalyticsQueryLog`, and Langfuse (`instant_pdf` + global tracing); persist `privacy_audit_logs` and `privacy_detection_metrics`; build tenant/global Admin configuration & privacy testing API endpoints.
7. **Phase 7 – Security Verification & Production Readiness:** Execute comprehensive unit, integration, E2E, tenant/user isolation, bypass prevention, prompt-injection, false-positive/negative benchmark, latency/streaming benchmark, fail-closed, and rollback/deployment readiness verification.

---

## 11. As-Built Remediation Status (All 7 Phases Complete)

All architectural gaps identified in Section 9 have been remediated:
- **Zero Direct Provider Bypass Vectors:** `AsyncOpenAI` (DB KB & `NEW_DB`), `ChatOpenAI` (`pandas_engine.py`), raw `httpx` (`decider.py`, `app/memory/app/main.py`), `GdoczaiClient` (`pdf_extractor.py`), and `multi_llm` all route through `UniversalAIGatewayClient` / `DocumentEgressGate` with cryptographically attested `TrustedOutputReceipt` binding (`PROVENANCE_PRODUCTION_READY = True`, `RECEIPT_PROVENANCE_PRODUCTION_READY = True`).
- **Telemetry & Log Scrubbing:** `[RAG_STREAM_COMPLETE]`, `[RERANKER_DEBUG] snippet=...`, raw extraction dumps, root logging (`PrivacyLogFilter`), `AppErrorLog`, `AnalyticsQueryLog`, `Memory` telemetry, and Langfuse masks are centralized through `app/modules/privacy_gateway/observability/telemetry_sanitizer.py`.
- **Outbound Stream & Response Enforcement:** `ResponseInspector` & `StreamPrivacyGuard` guard `DeepInfraLLMClient.stream_answer`, RAG WebSocket (`websocket_core.py`), Instant PDF (`qa_engine.py`, `conversation_adapter.py`), and DB KB synthesizers/streams.
- **Performance & Operational Readiness:** Sorted-interval `overlap_resolver.py` + boundary-chunked `presidio_detector.py` bring 56 KB end-to-end processing well within the <5,000 ms latency gate, backed by `app/modules/privacy_gateway/routes.py` and `docs/privacy_gateway/deployment_and_rollback.md`.
