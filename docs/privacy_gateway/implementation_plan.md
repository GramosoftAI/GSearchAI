# GSearchAI – Enterprise LLM Privacy Gateway: 7-Phase Implementation Plan

**Document Status:** Master Implementation Plan (Pending Explicit User Approval for Phase 1)  
**Target Module:** `app/modules/privacy_gateway/`  
**Rule:** Implement strictly phase-by-phase. Do not begin a phase until the preceding phase passes all completion criteria and receives explicit approval.

---

## Proposed File Structure (`app/modules/privacy_gateway/`)

```text
app/modules/privacy_gateway/
├── __init__.py
├── config.py                     # Gateway settings, fail-closed flags, key env references, mandatory floor rules
├── exceptions.py                 # PrivacyBlockedError, ApprovalRequiredError, MappingExpiredError, ProviderBypassError
├── schemas.py                    # PrivacyContext, EntityMatch, PolicyAction, MaskingResult, InspectionReport (Pydantic v2)
├── entity_registry.py            # Canonical SensitiveEntityType definitions, categories, default risk levels & actions
├── detection/
│   ├── __init__.py
│   ├── base.py                   # Recognizer Protocol, confidence normalization, overlap/span conflict resolver
│   ├── presidio_engine.py        # Local Microsoft Presidio AnalyzerEngine + spaCy NLP lifecycle & warm cache
│   ├── regex_recognizers.py      # Validated email, phone, card (Luhn), IP, DOB, medical ID, enterprise ID recognizers
│   ├── indian_ids.py             # Aadhaar (Verhoeff), PAN, Passport, DL, GSTIN (checksum), IFSC, UPI, IN phone, VRN
│   ├── secret_detector.py        # Passwords, JWTs, API keys, OAuth tokens, DB DSNs, PEM keys, cloud creds + entropy
│   ├── context_detector.py       # Windowed context boosters (medical/PHI, salary/HR, bank account, internal IP)
│   └── pipeline.py               # Unified local detection orchestrator (zero external model calls)
├── policy/
│   ├── __init__.py
│   ├── models.py                 # Global immutable floor rules + policy evaluation structures
│   ├── engine.py                 # Deterministic PolicyDecisionEngine (tenant, user/role, agent, source, provider, purpose)
│   └── validator.py              # Prevents lower-level tenant/agent overrides of mandatory global security rules
├── mapping/
│   ├── __init__.py
│   ├── crypto.py                 # Envelope encryption (KEK/DEK, HKDF-SHA256 + AES-256-GCM, key_version support)
│   ├── memory_store.py           # Request-scoped ephemeral mapping store with TTL & collision-resistant placeholders
│   ├── repository.py             # Async SQLAlchemy CRUD for privacy_* tables enforcing tenant_id & ownership
│   ├── tokenizer.py              # Scoped deterministic tokenization (tenant + namespace HMAC/keyed token)
│   └── unmasked_authorizer.py    # Controlled restoration gate (ownership, scope, expiry, policy, necessity checks)
├── enforcement/
│   ├── __init__.py
│   ├── transformer.py            # Applies MASK, REDACT, TOKENIZE, GENERALIZE, BLOCK, REQUIRE_APPROVAL
│   ├── payload_inspector.py      # Inspects structured messages, tool args/results, documents, DB rows, OCR text
│   ├── response_inspector.py     # Outbound LLM inspection: leaked PII/secrets, placeholder integrity, selective unmasking
│   └── stream_guard.py           # Stateful cross-chunk placeholder buffer, cancel/TTL fail-closed guard, high-risk hold
├── gateway/
│   ├── __init__.py
│   ├── universal_adapter.py      # Universal AI Provider Boundary (LLM, chat, query rewrite, SQL, structured outputs)
│   ├── embedding_adapter.py      # Privacy-enforced wrapper around EmbeddingGenerator / DeepInfraEmbeddingClient
│   ├── reranker_adapter.py       # Privacy-enforced wrapper around rerank_documents
│   ├── document_gate.py          # Policy & text gate before GdoczaiClient OCR, vision_ocr, and GCrawl web extraction
│   └── bypass_guard.py           # Egress registry + runtime/CI guard against raw AsyncOpenAI / ChatOpenAI / httpx calls
├── observability/
│   ├── __init__.py
│   ├── telemetry_sanitizer.py    # Centralized sanitizer for logs, exceptions, AnalyticsQueryLog, LLMStageUsageLog, Langfuse
│   └── audit_logger.py           # Writes sanitized events & metrics into privacy_audit_logs & privacy_detection_metrics
├── models.py                     # SQLAlchemy ORM models for all 9 privacy_* PostgreSQL tables
├── repository.py                 # Admin config CRUD (settings, policies, entity types, recognizers, provider policies)
├── service.py                    # Top-level PrivacyGatewayService facade
└── routes.py                     # Tenant/Admin REST API (config, custom entities, provider policies, test/audit endpoints)
```

---

## Cross-Phase Architecture Invariants

- **Local-Only Detection:** Never transmit raw unmasked content to external LLMs/APIs for PII classification or policy decisions.
- **Deterministic Policy & Fail-Closed Behavior:** Security actions are deterministic code, never LLM outputs. Errors inside detection, policy evaluation, encryption, or mapping storage halt external transmission (never falling back to plaintext).
- **Mandatory Floor Protection:** Secrets (`API_KEY`, `JWT`, `PASSWORD`, `PRIVATE_KEY`, `DB_CONNECTION_STRING`, `CLOUD_CREDENTIAL`) and global compliance rules cannot be set to `ALLOW` or reversible `MASK` by tenant/agent admins.
- **Alembic + RLS Registration:** All tenant-scoped `privacy_*` tables use Alembic migrations (`migrations/versions/`) AND are added to `tables_with_rls` + `required_tables` in `app/core/database.py` and imported in `migrations/env.py`.

---

## Phase 1 – Privacy Gateway Foundation

### Objectives & Scope
Build a standalone, modular, thoroughly tested Privacy Gateway core inside `app/modules/privacy_gateway/` capable of detecting sensitive entities and applying request-scoped placeholder masking and irreversible redaction without altering existing GSearchAI API workflows yet.

### Dependencies
- **Upstream Phase:** None (initial foundation).
- **External Python Packages (to be pinned in `requirements.txt` during Phase 1 execution, NOT now):**
  - `presidio-analyzer`
  - `presidio-anonymizer`
  - `spacy` + English NER model (e.g., `en_core_web_sm` or `en_core_web_lg` depending on memory/accuracy benchmark)
- **Existing Code Used:** `app/core/config.py`, Pydantic v2, `cryptography==46.0.6`.

### Expected New Files
- `app/modules/privacy_gateway/__init__.py`
- `app/modules/privacy_gateway/config.py`
- `app/modules/privacy_gateway/exceptions.py`
- `app/modules/privacy_gateway/schemas.py` (`PrivacyContext`, `EntityMatch`, `PolicyAction`, `SensitivityLevel`, `TransformationMode`, `SanitizationResult`)
- `app/modules/privacy_gateway/entity_registry.py`
- `app/modules/privacy_gateway/detection/{__init__,base,presidio_engine,regex_recognizers,indian_ids,secret_detector,context_detector,pipeline}.py`
- `app/modules/privacy_gateway/mapping/{__init__,memory_store}.py` (request-scoped mapping only)
- `app/modules/privacy_gateway/enforcement/{__init__,transformer}.py` (basic placeholder masking `<PERSON_001>`, `<EMAIL_001>` and irreversible `[REDACTED]`)
- `app/modules/privacy_gateway/service.py` (standalone `inspect_and_sanitize` / `restore_local` entrypoints)
- `tests/unit/privacy_gateway/test_detection_indian_ids.py`
- `tests/unit/privacy_gateway/test_detection_secrets_phi_pci.py`
- `tests/unit/privacy_gateway/test_overlap_and_confidence.py`
- `tests/unit/privacy_gateway/test_basic_masking_and_redaction.py`

### Expected Modified Files
- `requirements.txt` (add Presidio & spaCy dependencies)
- `app/core/config.py` (add `privacy_gateway_*` configuration flags, disabled or shadow/standalone mode until Phase 3/4)

### Testing Requirements
- Unit tests validating Aadhaar Verhoeff checksum (rejecting random 12-digit numbers), PAN/GSTIN/IFSC/Passport/DL/UPI/Indian phone regex + context validation, Luhn card checks + CVV context, PHI terms/medical IDs, secrets (`JWT`, `sk-...`, DSNs, PEM keys, passwords), overlapping span resolution, confidence thresholds, collision-resistant request-scoped placeholders, irreversible redaction, and fail-closed exception behavior on detector failure.

### Completion Criteria
- Standalone `PrivacyGatewayService.sanitize(...)` detects and transforms all baseline sensitive categories locally with `pytest tests/unit/privacy_gateway` 100% passing.
- Zero external API calls made during detection; existing application routes remain untouched and regression-free.

---

## Phase 2 – Policy Engine and Secure Mapping

### Objectives & Scope
Implement deterministic policy decisioning, persistent encrypted mapping storage, scoped tokenization, PostgreSQL Row-Level Security (RLS), and authorization-checked restoration.

### Dependencies
- **Upstream Phase:** Phase 1 complete and approved.
- **Existing Code Used:** `app/core/database.py` (RLS), `app/core/security.py` (JWT/visitor context), `app/modules/auth/models.py` (`User`, `Tenant`), `app/modules/connectors/slack/security.py` (AES-256-GCM + HKDF reference pattern).

### Expected New Files
- `app/modules/privacy_gateway/policy/{__init__,models,engine,validator}.py`
- `app/modules/privacy_gateway/mapping/{crypto,repository,tokenizer,unmasked_authorizer}.py`
- `app/modules/privacy_gateway/models.py` (ORM models for all 9 `privacy_*` tables)
- `migrations/versions/<rev>_add_privacy_gateway_tables.py` (Alembic migration with indexes, FK/UUID columns, RLS policies & `FORCE ROW LEVEL SECURITY` / `ENABLE ROW LEVEL SECURITY`)
- `tests/unit/privacy_gateway/test_policy_engine.py`
- `tests/unit/privacy_gateway/test_crypto_and_tokenizer.py`
- `tests/integration/privacy_gateway/test_mapping_rls_and_ttl.py`

### Expected Modified Files
- `app/core/database.py` (register tenant-scoped `privacy_*` tables in `tables_with_rls` and `required_tables`; ensure `init_db()` / `verify_rls_enabled()` recognize them)
- `migrations/env.py` (import `app.modules.privacy_gateway.models` for Alembic metadata)
- `app/core/config.py` (add dedicated `privacy_gateway_master_key` / `key_version` settings, distinct from `jwt_secret_key`, and default mapping TTL)

### Database / Schema Changes
Create Alembic migration adding:
1. `privacy_tenant_settings`
2. `privacy_policies`
3. `privacy_entity_types`
4. `privacy_recognizer_configs`
5. `privacy_mapping_sessions`
6. `privacy_mapping_entries` (ciphertext blobs, nonce, `key_version`, HMAC lookup index — **never plaintext sensitive values**)
7. `privacy_provider_policies`
8. `privacy_audit_logs`
9. `privacy_detection_metrics`

All tenant-owned tables enforce `tenant_id` NOT NULL + RLS policy (`current_setting('app.current_tenant', true)` matching `app/core/database.py` conventions) + indexes on `(tenant_id, session_id, expires_at)` and `(tenant_id, target_scope)`.

### Testing Requirements
- Deterministic precedence tests confirming mandatory global floor rules cannot be overridden by tenant/agent settings (e.g., secrets remain `REDACT` or `BLOCK`).
- Envelope encryption + key rotation (`key_version`) tests + no-plaintext verification against raw DB rows.
- Cross-tenant and cross-user isolation tests on `privacy_mapping_sessions` and `privacy_mapping_entries`.
- Tokenization consistency within same `(tenant_id, namespace)` and unlinkability across tenants/namespaces.
- TTL expiry + restoration authorization tests (`UnmaskAuthorizer` rejecting wrong user, expired session, wrong agent/purpose, or non-restorable entities).

### Completion Criteria
- `alembic upgrade head` & `alembic downgrade` verified cleanly against PostgreSQL; `verify_rls_enabled()` and `verify_runtime_database_role()` pass; `privacy_audit_events` enforces append-only immutability (`UPDATE`/`DELETE`/`TRUNCATE` blocked); all Phase 1–2 unit & PostgreSQL RLS integration tests pass.
- See [phase2_hardening_and_phase3_contract.md](file:///e:/graphmind/graphmind/docs/privacy_gateway/phase2_hardening_and_phase3_contract.md) for the mandatory `NOSUPERUSER NOBYPASSRLS` runtime role separation, least-privilege audit grants, and the Phase 3 `TrustedOutputReceipt` provenance contract.

---

## Phase 3 – Universal AI Provider Integration

### Objectives & Scope
Establish the mandatory outbound AI enforcement boundary (`UniversalAIProviderGateway`) and eliminate all direct SDK / raw HTTP bypasses across the backend so every external LLM, embedding, reranking, OCR, or web-tool call passes through payload-level inspection and provider policy enforcement. Provider adapters must use the internal receipt-issuance capability (`app/modules/privacy_gateway/provenance.py`, omitted from public package exports) to mint request-bound `TrustedOutputReceipt` instances **only** immediately after receiving and validating a real external provider response using the exact outbound sanitized request and returned response — never exposing receipt issuance to routes, user-facing services, or general app code, as specified in [phase2_hardening_and_phase3_contract.md](file:///e:/graphmind/graphmind/docs/privacy_gateway/phase2_hardening_and_phase3_contract.md). (The receipt contract is not production-usable until Phase 3 adapters enforce this boundary.)

### Dependencies
- **Upstream Phase:** Phases 1 and 2 complete and approved.

### Expected New Files
- `app/modules/privacy_gateway/enforcement/payload_inspector.py`
- `app/modules/privacy_gateway/gateway/{__init__,universal_adapter,embedding_adapter,reranker_adapter,document_gate,bypass_guard}.py`
- `tests/unit/privacy_gateway/test_universal_provider_boundary.py`
- `tests/unit/privacy_gateway/test_bypass_prevention.py`

### Expected Modified Files
- `app/core/llm/deepinfra_llm.py` (`DeepInfraLLMClient.generate`, `generate_cloud`, `generate_with_usage`, `generate_answer`, `stream_answer`, `rerank_documents`, `vision_ocr` routed through gateway inspection & provider policy checks)
- `app/core/embeddings.py` & `app/core/llm/deepinfra.py` (`EmbeddingGenerator`, `DeepInfraEmbeddingClient`, `DeepInfraEmbedder` routed through `embedding_adapter`)
- `app/core/query_rewriter.py` & `app/modules/rag/orchestrator/query_rewriter.py` (pass `PrivacyContext` through gateway)
- Direct `AsyncOpenAI` call sites migrated to `UniversalLLMProviderAdapter`:
  - `app/modules/database_knowledgebase/answering/grounded_synthesizer.py`
  - `app/modules/database_knowledgebase/sql_generator/{grounded_generator,query_enricher}.py`
  - `app/modules/database_knowledgebase/resolution/{drafter,value_indexer}.py`
  - `app/modules/database_knowledgebase/structured_records/{hybrid_orchestrator,structured_knowledge_service}.py`
  - `app/modules/NEW_DB/{doc_generator,sql_generator,synthesizer}.py`
- Direct `ChatOpenAI` & `httpx` AI call sites migrated:
  - `app/modules/rag/pandas_engine.py` (`PandasQueryEngine` wrapped/backed by gateway-governed transport)
  - `app/modules/database_knowledgebase/knowledge/retrieval/decider.py`
  - `app/memory/app/main.py` (shared Privacy Gateway invocation or internal gateway enforcement)
- Cloud document/web gates:
  - `app/core/pdf_extractor.py` (`_extract_gdocz` + LLM repair/reconstruct + `vision_ocr` gated by `document_gate`)
  - `app/modules/knowledge_bases/services/{scraper_service,monitor_service}.py` (URL & extracted content policy check)
- Deprecate/wire `app/core/multi_llm/` (`LLMGateway`/`LLMRouter`) so it either delegates cleanly to `privacy_gateway` or raises if used raw.

### Testing Requirements
- Mocked outbound HTTP transport tests verifying zero unmasked secrets/PII ever appear in wire payloads across `DeepInfraLLMClient`, `EmbeddingGenerator`, reranker, migrated `AsyncOpenAI` modules, `PandasQueryEngine`, `LLMDecider`, and `PDFExtractor`.
- AST/static + runtime `bypass_guard` tests failing if any production module outside `app/modules/privacy_gateway/gateway/` instantiates `openai.AsyncOpenAI`, `langchain_openai.ChatOpenAI`, or posts directly to `api.deepinfra.com`.
- Provider retry/error tests verifying **fail-closed** handling (privacy processing failure aborts external request cleanly rather than retrying plaintext).

### Completion Criteria
- Zero direct external AI client calls remain outside `app/modules/privacy_gateway/gateway/`; all Phase 3 bypass and adapter tests pass.

---

## Phase 4 – GSearchAI Module Integration

### Objectives & Scope
Propagate rich, accurate `PrivacyContext` (tenant, user, role, agent, session, KB, source type, purpose, Instant PDF `PrivacyPolicyConfig`, DB column sensitivity) across every GSearchAI workflow end-to-end while preserving retrieval quality, citations, Instant PDF highlighting, and SQL/DuckDB execution correctness.

### Dependencies
- **Upstream Phase:** Phases 1–3 complete and approved.

### Expected New Files
- `tests/integration/privacy_gateway/test_conversation_and_rag_flow.py`
- `tests/integration/privacy_gateway/test_instant_pdf_privacy_preserving_citations.py`
- `tests/integration/privacy_gateway/test_db_kb_parameterized_flow.py`
- `tests/integration/privacy_gateway/test_connectors_and_embed_flow.py`

### Expected Modified Files
- **Conversation & RAG/GraphRAG:** `app/modules/chats/{service,routes,knowledge_service}.py`, `app/modules/rag/{service,pipeline,websocket_core,routes}.py`, `app/modules/rag/orchestrator/{fast_query_analyzer,query_analyzer,validator}.py`, `app/modules/rag/graph/nodes/*.py`, `app/core/memory/{personalization,consolidation}.py`
  - Ensure retrieved chunks, Neo4j triplets/nodes, chat history, and episodic memories are inspected under unified request/session `PrivacyContext` before generation/reranking.
  - Prevent raw PII from being synced into Neo4j via `ChatKnowledgeService.sync_turn_to_graph`.
  - Update `NumericValidator` (`rag/orchestrator/validator.py`) & `enrich_chunk_citations` (`rag/citation_utils.py`) to ignore/understand Privacy Gateway placeholder markers cleanly.
- **Instant PDF:** `app/modules/instant_pdf/{orchestrator,processing/manager,extractors/ocr_engine,intelligence/qa_engine,intelligence/retriever,intelligence/reranker,intelligence/evidence,integration/conversation_adapter,routes}.py`
  - Respect `PrivacyPolicyConfig` (`strict_local_only`, `allow_external_embeddings`, `allow_external_reranking`, `allow_vision_ocr_fallback`).
  - Keep local PDF page offsets/highlight geometry intact while ensuring outbound QA/rerank/embedding text passes through the gateway; also resolve/handle pre-existing `ocr_engine.py:49` & `reranker.py:96` signature/index mismatches safely.
- **Document & Connector Ingestion Workers:** `app/modules/jobs/worker.py`, `app/modules/knowledge_bases/{routes,service,kb_summary}.py`, `app/worker/jobs/{email_processing,embedding,graph_update}.py`, `app/modules/connectors/slack/{routes,worker,events}.py`, `app/modules/connectors/{google,onedrive,sharepoint}/*`
  - Inspect & enforce policy prior to S3 parsed storage / external embedding / entity extraction / Neo4j graph writes.
- **Database Knowledgebase & `NEW_DB`:** `app/modules/database_knowledgebase/{routes,service,streaming/streamer}.py` and subcomponents (`schema_doc/*`, `sql_generator/*`, `answering/*`, `structured_records/hybrid_orchestrator.py`)
  - Quarantine PII-containing sample values prior to `value_indexer` embeddings or schema cheat-sheet prompts.
  - Handle local safe binding for authorized query filters before SQL execution, followed by re-masking/sanitization of raw SQL result rows before outbound answer synthesis.
- **Website Embedded Agent:** `app/modules/Embed/routes.py` (pass visitor identity/token provenance and public-widget strict policy floor across both HTTP streaming and `/chats/{agent_id}/ws`).

### Testing Requirements
- End-to-end integration tests for: Chat REST + WebSocket RAG, Instant PDF upload -> query -> `/highlighted-preview` + `/highlight` citations, Ingestion ARQ pipeline, DB KB query + SSE flow, Slack worker `execute_rag`, and Embed widget anonymous visitor session isolation.
- Verify DB `value_indexer` and `ChatKnowledgeService` do not transmit unmasked PII/secrets externally.

### Completion Criteria
- All GSearchAI modules construct valid `PrivacyContext`, route through the gateway, and preserve existing API contracts, citation links, Instant PDF highlighting, and SQL accuracy.

---

## Phase 5 – Response Inspection and Streaming Protection

### Objectives & Scope
Secure the outbound boundary across both buffered HTTP JSON responses and token-level streaming (WebSockets and SSE) so partial placeholders across chunk boundaries are recognized accurately, unauthorized/hallucinated placeholders are blocked or left masked, newly generated secrets/PII in LLM output are sanitized, and selective unmasking is strictly authorized.

### Dependencies
- **Upstream Phase:** Phases 1–4 complete and approved.

### Expected New Files
- `app/modules/privacy_gateway/enforcement/response_inspector.py`
- `app/modules/privacy_gateway/enforcement/stream_guard.py`
- `tests/unit/privacy_gateway/test_stream_guard_chunk_splits.py`
- `tests/unit/privacy_gateway/test_response_inspector_and_unmasking.py`
- `tests/integration/privacy_gateway/test_websocket_and_sse_streaming_privacy.py`

### Expected Modified Files
- `app/core/llm/deepinfra_llm.py` (`stream_answer` wrapped with `StreamPrivacyGuard`)
- `app/modules/rag/websocket_core.py` & `app/modules/rag/adapters.py` (`DashboardAdapter`, `EmbedAdapter` receive pre-validated/selectively-unmasked tokens; partial persistence `_persist_partial` stores privacy-safe content; cancellation flushes/aborts fail-closed)
- `app/modules/instant_pdf/intelligence/qa_engine.py` & `integration/conversation_adapter.py` (`stream_qa` & `LoopEvent` output guard)
- `app/modules/database_knowledgebase/streaming/{streamer,sanitizer}.py` (SSE output guard & high-risk full-buffer mode)
- `app/modules/Embed/routes.py` (HTTP `StreamingResponse` output guard)

### Testing Requirements
- Adversarial chunk-split tests: `<PER` | `SON_001>`, character-by-character token streams, nested/malformed brackets, incomplete trailing tokens on WebSocket disconnect or stream cancellation.
- Unauthorized restoration tests (wrong user/tenant/expired session, non-restorable entity like secret/high-risk PHI) ensuring placeholders stay masked or are redacted.
- Hallucinated/probed placeholder tests (model fabricating `<PERSON_999>` or another session's token) ensuring cross-session lookup never happens.
- High-risk policy test verifying full-response hold mode buffers and inspects the entire completion before emitting bytes.

### Completion Criteria
- Zero raw PII/secret leaks or truncated half-placeholders escape across `DashboardAdapter`, `EmbedAdapter`, SSE streams, or persisted `ChatMessage` rows; all Phase 5 tests pass.

---

## Phase 6 – Observability and Admin Configuration

### Objectives & Scope
Eliminate remaining log/trace/DB telemetry leaks across the entire platform, integrate privacy-safe metrics and audit logging, and expose governed admin endpoints for tenant configuration, custom entity definitions, provider policies, and interactive testing.

### Dependencies
- **Upstream Phase:** Phases 1–5 complete and approved.

### Expected New Files
- `app/modules/privacy_gateway/observability/{__init__,telemetry_sanitizer,audit_logger}.py`
- `app/modules/privacy_gateway/repository.py`
- `app/modules/privacy_gateway/routes.py` (automatically mounted by `app/main.py:load_routers()`)
- `tests/unit/privacy_gateway/test_telemetry_and_langfuse_sanitization.py`
- `tests/integration/privacy_gateway/test_admin_routes_and_audit_logs.py`

### Expected Modified Files
- `app/core/llm/deepinfra_llm.py` (remove/sanitize `[RAW_PROMPT_DUMP]` at line 773 and `full_text[:200]` at line 872; sanitize `_log_usage_to_db` `query_preview`)
- `app/core/llm/deepinfra.py` (remove/sanitize raw `text[:50]` / `snippet=text[:80]!r` logs)
- `app/core/pdf_extractor.py` (remove stdout `print(f"RAW LLM RESPONSE: {response}")` at line 1078)
- `app/modules/rag/service.py` (sanitize `[RAG_STREAM_COMPLETE]` log at line 1891 & `_log_query_analytics_safely` query storage)
- `app/modules/rag/pipeline.py` (sanitize `[RERANKER_DEBUG] snippet=...` log at line 1573)
- `app/modules/analytics/repository.py` (sanitize `query_text` in `LLMStageUsageLog` / `AnalyticsQueryLog`)
- `app/core/logging.py`, `app/core/error_logger.py`, `app/core/middleware.py` (attach telemetry sanitizing filter/formatter so tracebacks & request logs scrub PII/secrets)
- `app/modules/instant_pdf/observability/sanitization.py` & `tracing.py` (delegate to centralized `telemetry_sanitizer` for PII+secrets while preserving Instant PDF Langfuse tests and existing span attributes/cost metrics)
- `app/core/database.py` (optional/recommended hardening: bring `app_error_logs` under telemetry sanitization or RLS review)

### Testing Requirements
- Verify Langfuse `make_langfuse_mask` + existing `tests/test_instant_pdf_langfuse.py` continue passing while additionally scrubbing Aadhaar, PAN, emails, phones, cards, and secrets.
- Inspect captured logs and DB rows (`LLMStageUsageLog`, `AnalyticsQueryLog`, `AppErrorLog`, `privacy_audit_logs`) during sample PII runs to prove **zero** plaintext sensitive values are persisted.
- Admin API authorization tests (`User.is_admin` / tenant checks), custom recognizer CRUD validation, ReDoS protection on tenant custom regexes, and verification that admin API rejects attempts to weaken mandatory global rules.

### Completion Criteria
- Zero `[RAW_PROMPT_DUMP]` or sensitive log/trace leaks; operational metrics + `privacy_audit_logs` active; Instant PDF Langfuse tests and new Phase 6 tests pass 100%.

---

## Phase 7 – Security Verification and Production Readiness

### Objectives & Scope
Conduct exhaustive adversarial security verification, accuracy benchmarking, load/latency profiling, fail-closed chaos tests, and operational runbooks prior to production rollout.

### Dependencies
- **Upstream Phase:** Phases 1–6 complete and approved.

### Expected New Files
- `tests/security/privacy_gateway/test_tenant_and_user_isolation.py`
- `tests/security/privacy_gateway/test_prompt_injection_and_exfiltration.py`
- `tests/security/privacy_gateway/test_direct_provider_bypass.py`
- `tests/security/privacy_gateway/test_fail_closed_chaos.py`
- `tests/benchmarks/privacy_gateway/test_detection_f1_indian_enterprise.py` (curated synthetic PII/Indian ID/PHI/PCI/secret dataset evaluating precision, recall, false-positive/negative rates)
- `tests/benchmarks/privacy_gateway/test_latency_and_streaming_overhead.py`
- `docs/privacy_gateway/deployment_and_rollback.md`

### Expected Modified Files
- `docs/privacy_gateway/architecture_assessment.md` (final as-built parity update if minor adjustments occurred during Phases 1–6)
- Only targeted bug fixes / threshold tuning in `app/modules/privacy_gateway/` if discovered during security verification (no architectural rewrites).

### Testing Requirements
- **Full Suite Execution:** Unit, integration, E2E, WebSocket/SSE streaming, DB KB, Instant PDF, Embed, Slack/connectors, and security suites.
- **Adversarial Scenarios:** Prompt injection asking LLM to reveal `<PERSON_001>` / decode tokens, cross-tenant session token replay, expired mapping access, corrupted ciphertext, DB connection drop, Presidio failure, and network bypass attempts (`AsyncOpenAI` / `httpx` monkeypatch verification).
- **Performance Targets Verified:** Measure p50/p95 local detection + masking latency per chunk/message, memory footprint per worker process (spaCy model sharing), and streaming TTFT (time-to-first-token) impact.

### Completion Criteria
- 100% pass rate on all unit, integration, E2E, security, bypass, fail-closed, and regression suites (including `tests/unit/database_knowledgebase/test_security_and_sanitizer.py` and `tests/test_instant_pdf_langfuse.py`).
- Documented precision/recall metrics, latency budget sign-off, and tested Alembic migration / feature-flag rollback runbook.

---

## As-Built Completion Status (Phases 1–7)

All seven phases of the centralized Enterprise LLM Privacy Gateway have been implemented:
- **Phase 1–2:** Local multi-detector PII & secret detection (`secret_detector.py`, `regex_detector.py`, `presidio_detector.py`, `custom_detector.py`), deterministic `PolicyEngine` with immutable global mandatory secret floors, envelope-encrypted persistent mappings (`EnvelopeCryptoService`), PostgreSQL RLS & append-only triggers (`PrivacyAuditService`), and default-deny `UnmaskAuthorizer`.
- **Phase 3:** `UniversalAIGatewayClient`, `PrivacyGatewayEgressEnforcer`, `DeepInfraProviderAdapter`, `GatewayOpenAICompatClient`, `GatewayLangChainChatModel`, `DocumentEgressGate`, cryptographic `TrustedOutputReceipt` binding (`PROVENANCE_PRODUCTION_READY = True`, `RECEIPT_PROVENANCE_PRODUCTION_READY = True`), and complete elimination of direct SDK/provider URL bypasses in `app/`.
- **Phase 4:** Fail-closed `PrivacyRequestContext` propagation across RAG (REST/WS), Instant PDF (upload/OCR/embedding/rerank/QA), Embed widget, Database KB, `NEW_DB`, Knowledge Base ingestion/ESDIP/Outlook/Excel, Ontology, Memory service, Triplets, and Slack connectors.
- **Phase 5:** Outbound `ResponseInspector` & stateful `StreamPrivacyGuard` handling split placeholders/secrets across WebSocket/SSE/transport streams and rejecting unowned/forged placeholders.
- **Phase 6:** Centralized telemetry & Langfuse scrubber (`telemetry_sanitizer.py`, `PrivacyLogFilter`), scrubbed query/error/analytics logging, and tenant-isolated RBAC Admin Configuration & Audit API (`app/modules/privacy_gateway/routes.py`).
- **Phase 7:** $O(N \log N)$ sorted-interval `overlap_resolver.py`, boundary-chunked `presidio_detector.py` (reducing 56KB benchmark from ~6.6s to ~2.05s), static AST bypass tests, fail-closed chaos tests, precision/recall/latency benchmarks, and `docs/privacy_gateway/deployment_and_rollback.md`.
