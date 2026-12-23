# Phase 3 – Stage 3.1: Universal AI Provider Abstraction & Egress Contract

**Status:** Stage 3.1 implemented on `fix/privacy-gateway-phase2-final-hardening` (no existing GSearchAI provider clients or business workflows migrated yet; Stages 3.2–3.7 not started).

---

## 1. Existing Provider Architecture Summary (Verified Against Source)

| Channel | File(s) | Current Method / Entry Signatures | Identified Gaps |
| --- | --- | --- | --- |
| Primary LLM Singleton | `app/core/llm/deepinfra_llm.py` (`DeepInfraLLMClient`) | `vision_ocr`, `generate`, `generate_cloud`, `generate_with_usage`, `stream_answer`, `generate_answer`, `rerank_documents` | Logs `[RAW_PROMPT_DUMP]` and `full_text[:200]`; swallows stream errors into text strings; no Privacy Gateway egress enforcement |
| Embeddings | `app/core/llm/deepinfra.py` (`DeepInfraEmbeddingClient`, `DeepInfraEmbedder`), `app/core/embeddings.py` (`EmbeddingGenerator`) | `generate_embedding`, `generate_embedding_with_usage`, `generate_embeddings_batch`, `generate_embeddings_batch_with_usage`, `embed`, `embed_single` | Logs `text[:50]` / `snippet=text[:80]!r`; in-memory cache without Privacy Gateway inspection |
| Direct `openai.AsyncOpenAI` (10 files) | 7 files in `app/modules/database_knowledgebase/`, 3 files in `app/modules/NEW_DB/` | Per-class `_get_client()` / inline `AsyncOpenAI` | Completely bypasses `DeepInfraLLMClient` and privacy enforcement |
| LangChain `ChatOpenAI` | `app/modules/rag/pandas_engine.py` (`PandasQueryEngine`) | `self.llm`, `self.router_llm` | Completely bypasses `DeepInfraLLMClient` and privacy enforcement |
| Raw `httpx.AsyncClient` AI calls | `app/modules/database_knowledgebase/knowledge/retrieval/decider.py`, `app/memory/app/main.py`, `app/main.py` (`keep_warm_embedding_model`) | Direct POST to `/chat/completions` & `/embeddings` | Bypasses all centralized LLM wrappers |
| Cloud OCR / Web SaaS | `app/core/pdf_extractor.py` (`_extract_gdocz`), `scraper_service.py`, `monitor_service.py` | Raw PDF / URL external transmission | No unified image/document egress gate outside Instant PDF `PrivacyPolicyConfig` |
| Orphaned Scaffolding | `app/core/multi_llm/` | Unused (`pricing.py` reads YAML config only) | Not wired into runtime |

---

## 2. Stage 3.1 Package Layout (`app/core/llm/gateway/`)

Zero business module imports, zero circular imports with `app/modules/privacy_gateway/`, zero changes to `app/core/llm/__init__.py` or existing provider clients:

- `exceptions.py` — Content-safe fail-closed exception hierarchy (`AIGatewayError`, `EgressContextValidationError`, `ProviderConfigurationError`, `ProviderNotRegisteredError`, `ProviderOperationNotSupportedError`, `EgressEnforcementError`, `ProviderIdentityMismatchError`, `ProviderExecutionError`, `ProvenanceValidationError`).
- `telemetry.py` — Strict allowlist single-line JSON structured logger (`ALLOWED_GATEWAY_LOG_FIELDS`, `sanitize_log_fields`, `log_gateway_event`); drops free text, prompts, responses, PII, PHI, secrets, mappings, and keys.
- `context.py` — Strict validator requiring explicit non-empty `request_id`, `tenant_id`, `user_id`, `session_id`, `agent_id`, `source_module`, and `purpose` (never inferred from prompt text); validates `provider_id` / `model_id` and blocks reserved untrusted source labels.
- `contracts.py` — Pydantic v2 (`extra="forbid"`, `frozen=True` where immutable, `repr=False` on all sensitive fields) schemas covering:
  - Operations: `TEXT_GENERATION`, `TEXT_GENERATION_WITH_USAGE`, `STREAM_GENERATION`, `EMBEDDING`, `RERANKING`, `VISION_OCR`.
  - Options/target: `ProviderRequestOptions`, `ProviderTargetConfig`.
  - Requests: `TextGenerationRequest`, `StreamGenerationRequest`, `EmbeddingRequest`, `RerankRequest`, `VisionOCRRequest` (default `allow_external_image_transmission=False`).
  - Sanitized egress payloads (only type accepted by `ProviderAdapter`): `SanitizedTextGenerationPayload`, `SanitizedStreamGenerationPayload`, `SanitizedEmbeddingPayload`, `SanitizedRerankPayload`, `SanitizedVisionOCRPayload`.
  - Responses: `TextGenerationResponse`, `GenerationWithUsageResponse`, `StreamEvent`, `EmbeddingResponse`, `RerankResponse` (indices + scores only, no raw chunk echo), `VisionOCRResponse`, `OutputProvenanceRecord`.
- `adapter.py` — Abstract `ProviderAdapter` accepting only immutable `Sanitized*Payload` models.
- `registry.py` — Explicit `ProviderRegistry` verifying adapter type, unique `provider_id`, and `supported_operations`.
- `egress.py` — Mandatory 10-step `PrivacyGatewayEgressEnforcer` invoking `PrivacyGateway.sanitize_async` across every outbound text field under one shared `RequestMappingScope`, enforcing fail-closed persistence requirements and policy rejections before any adapter call, computing canonical SHA-256 request digests.
- `provenance.py` — Read-only provenance status, `PROVENANCE_PRODUCTION_READY = False`, `build_pre_adapter_provenance()`, and `validate_receipt_bindings()`. Deliberately does **not** import `app.modules.privacy_gateway.provenance` or hold any receipt-signing capability.
- `client.py` — Application-facing `UniversalAIGatewayClient` enforcing context validation -> registry lookup -> mandatory egress sanitization -> adapter call -> provider/model/operation identity verification -> safe structured logging.

---

## 3. Provenance & Streaming Limitations (Pre-Stage 3.2)

- **Receipt Provenance:** `PROVENANCE_PRODUCTION_READY` remains `False`. Real `TrustedOutputReceipt` issuance is **not** wired in Stage 3.1; `OutputProvenanceRecord` reports `status="unavailable_pre_adapter"` (generative/OCR) or `"not_applicable_non_generative"` (embedding/reranking) with `receipt=None`. Real Stage 3.2+ provider adapters will issue receipts strictly after receiving and validating actual external provider responses over the exact sanitized outbound payload.
- **Streaming Contract:** `stream_text()` sanitizes the entire outbound request *before* opening `adapter.stream_text()`, computes incremental SHA-256 of streamed deltas without buffering the full completion, closes the inner iterator on cancellation/error, and preserves `asyncio.CancelledError`, `TimeoutError`, and content-safe `ProviderExecutionError` without swallowing exceptions. Phase 5 response inspection and placeholder unmasking are not implemented in Stage 3.1.
