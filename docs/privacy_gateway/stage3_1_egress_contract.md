# Phase 3 – Stage 3.1: Universal AI Provider Abstraction & Egress Contract

**Status:** Stage 3.1 implemented with security review corrections on branch `review/privacy-gateway-stage3-1` (base Phase 2 commit `412d9cb21f59521f49559a31cefb0a37598eefc2`). No existing GSearchAI provider clients or business workflows have been migrated yet; Stages 3.2–3.7 are not started.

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

Zero business module imports, zero circular imports with `app/modules/privacy_gateway/`, zero changes to `app/core/llm/__init__.py` or existing provider clients, zero database migrations:

- `exceptions.py` — Content-safe fail-closed exception hierarchy (`AIGatewayError`, `EgressContextValidationError`, `ProviderConfigurationError`, `ProviderNotRegisteredError`, `ProviderOperationNotSupportedError`, `EgressEnforcementError`, `ProviderIdentityMismatchError`, `ProviderExecutionError`, `ProvenanceValidationError`).
- `telemetry.py` — Strict allowlist single-line JSON structured logger (`ALLOWED_GATEWAY_LOG_FIELDS`, `sanitize_log_fields`, `log_gateway_event`); drops free text, prompts, responses, PII, PHI, secrets, mappings, and keys.
- `context.py` — Strict validator requiring explicit non-empty `request_id`, `tenant_id`, `user_id`, `session_id`, `agent_id`, `source_module`, and `purpose` (never inferred from prompt text); validates `provider_id` / `model_id` and blocks reserved untrusted source labels.
- `immutability.py` — `freeze_json_value()` (recursive `Mapping` → `types.MappingProxyType`, `list`/`tuple` → `tuple`, rejects non-string keys, non-JSON types, `NaN`/`Infinity`, enforces depth/node/byte limits), `thaw_json_value()`, and canonical `v: 2` SHA-256 request digest (`compute_effective_request_digest`, `compute_payload_digest`) covering identity context, operation, complete target/options, and every sanitized body field.
- `image_auth.py` — Policy-bound external image transmission contracts (`ImageTransmissionAuthorizationRequest`, `ImageTransmissionAuthorization`, `ImageTransmissionAuthorizer`), HMAC signing helper (`sign_image_transmission_authorization`, intentionally NOT exported from `__init__.py`), and fail-closed verifier (`verify_image_transmission_authorization`).
- `contracts.py` — Pydantic v2 (`extra="forbid"`, `frozen=True`, `arbitrary_types_allowed=True` where frozen `MappingProxyType` is stored, `repr=False` on sensitive fields) schemas, `ALLOWED_TASK_LABELS`, `EgressAttestation`, and `Sanitized*Payload` models.
- `adapter.py` — Abstract `ProviderAdapter` with guarded public template methods verifying gateway-issued HMAC attestation, recomputed `v: 2` digest, and single-use active dispatch ticket before delegating to subclass `_<operation>` hooks.
- `registry.py` — Explicit `ProviderRegistry` with public `resolve()` **removed**; `_resolve_for_gateway()` requires the unexported `_GATEWAY_DISPATCH_CAPABILITY` sentinel; locks adapters to a single gateway instance and prohibits post-binding replacement.
- `egress.py` — Mandatory fail-closed `PrivacyGatewayEgressEnforcer` sanitizing every provider-bound text field under one shared `RequestMappingScope`, enforcing policy-bound image authorization, minting per-instance CSPRNG HMAC `EgressAttestation` records, and managing single-use in-flight dispatch tickets.
- `provenance.py` — Read-only provenance status, `PROVENANCE_PRODUCTION_READY = False`, `build_pre_adapter_provenance()`, and `validate_receipt_bindings()`. Deliberately does **not** import `app.modules.privacy_gateway.provenance` or hold any receipt-signing capability.
- `client.py` — Application-facing `UniversalAIGatewayClient` holding `self._registry` privately, enforcing strict streaming completion state validation, closing inner streams on every exit path, and verifying response identity.

---

## 3. Complete Provider-Bound Field Sanitization Matrix

| Field | Handling | Covered in `v: 2` Digest? |
| --- | --- | --- |
| `ChatMessage.content` | Sanitized via `PrivacyGateway.sanitize_async` in shared scope | Yes |
| `ChatMessage.name` | Sanitized via `PrivacyGateway.sanitize_async` in shared scope | Yes |
| `ChatMessage.tool_call_id` | Sanitized via `PrivacyGateway.sanitize_async` in shared scope | Yes |
| `ProviderRequestOptions.stop` | Coerced to bounded `tuple[str, ...]`; every item sanitized in shared scope | Yes |
| `ProviderRequestOptions.task_label` | Strict explicit allowlist (`ALLOWED_TASK_LABELS`), re-checked in `egress.py` | Yes |
| `ProviderRequestOptions.json_schema` | Recursively frozen (`MappingProxyType`/`tuple`); non-keyword keys and string values sanitized in shared scope (preserving structural JSON Schema keywords, primitive `type` literals, draft `$schema` URIs, and standard `format` tokens); sibling key collisions fail closed | Yes |
| `ProviderRequestOptions.fallback_models` | Validated by `validate_model_id` | Yes |
| Numeric / literal options | Finite floats (`NaN`/`Inf` rejected), bounded ints/bools/strict `Literal` values | Yes |
| `EmbeddingRequest.texts` | Every string sanitized in shared scope | Yes |
| `RerankRequest.query`, `documents` | Query and every document sanitized in shared scope | Yes |
| `VisionOCRRequest.instruction` | Sanitized in shared scope | Yes |
| `VisionOCRRequest.image_bytes` | Coerced to immutable `bytes`; raw egress requires unexpired HMAC-verified `ImageTransmissionAuthorization` from `privacy_policy_layer` bound to all 14 request/provider/model/purpose/`source_module`/operation/action/`mime_type`/`image_sha256`/`image_size_bytes` fields | Yes (`image_sha256`, `image_size_bytes`, `image_authorization_id`) |

---

## 4. Security Review Controls & Streaming Contract

1. **Image Transmission Authorization:** `VisionOCRRequest.allow_external_image_transmission=True` is only a caller opt-in flag and never authorizes egress independently. Default `image_authorizer=None` fails closed (`external_image_policy_authorizer_missing`). Policy decisions must carry `decision="approved"`, `decision_source="privacy_policy_layer"`, `action="external_image_transmission"`, unexpired UTC timestamps (`<= 300s` TTL), exact matches across tenant/user/session/agent/request/provider/model/operation/purpose/`source_module`/`mime_type`/`image_sha256`/`image_size_bytes`, and a valid `v: 2` HMAC-SHA256 signature.
2. **Egress Attestation & Single-Use Dispatch:** Every `PrivacyGatewayEgressEnforcer` generates an ephemeral 256-bit CSPRNG key (`_attestation_key`) and unique `instance_id`. Every `Sanitized*Payload` carries an `EgressAttestation` bound to the recomputed `v: 2` digest, request ID, operation, provider, model, and short TTL. `ProviderAdapter` template guards reject unbound adapters, cross-gateway attestations, expired attestations, modified payloads (via live digest recomputation), forged payloads, and direct calls outside an active `UniversalAIGatewayClient` dispatch window (single-use in-flight ticket popped atomically under lock).
3. **Deep Immutability:** `ProviderRequestOptions.json_schema` is recursively copied and frozen (`MappingProxyType` / `tuple`), preventing both caller-side post-construction mutation and in-place nested mutation after sanitization. `thaw_json_value()` produces detached copies for serialization.
4. **Strict Streaming State Machine:** `stream_text()` enforces `OPEN` → `0+ delta` → `0..1 usage` (at most one `usage` across both standalone `usage` events and `complete.usage`) → `exact 1 complete` (requiring explicit verified `metadata`, safe non-empty `finish_reason`, and empty `text_delta`) → `COMPLETED`. Rejects premature EOF, empty EOF, duplicate `usage`, usage duplicated on `complete`, duplicate `complete`, trailing events after `complete`, `delta` after `usage`, malformed chunk types, and mixed-role events with content-safe `ProviderExecutionError`. Always awaits `inner_stream.aclose()` on completion, error, cancellation, timeout, or early consumer `break`, and preserves `asyncio.CancelledError` and `TimeoutError` verbatim.

---

## 5. Honest Trust-Boundary & Residual Limitations

- **In-Process Python Boundary (Not Hard Isolation):** Underscore-prefixed methods (`_generate_text`, `_resolve_for_gateway`, `_authorize_dispatch`), unexported capability sentinels (`_GATEWAY_DISPATCH_CAPABILITY`), unexported signers (`sign_image_transmission_authorization`), and in-memory HMAC keys provide strong defense-in-depth against accidental bypass, forged Pydantic models, and careless misuse. They do **not** provide hard isolation against untrusted or compromised Python code executing in the same interpreter process (which could inspect attributes, access `_attestation_key`, or invoke `_generate_text` directly). True hard isolation requires running provider adapters in a separate OS process/service holding outbound API credentials, paired with network egress firewalling and CI AST bypass checks (Phase 3 later stages / Phase 7).
- **Receipt Provenance:** `PROVENANCE_PRODUCTION_READY` remains `False`. Real `TrustedOutputReceipt` issuance is not wired in Stage 3.1; `OutputProvenanceRecord` reports `status="unavailable_pre_adapter"` (generative/OCR) or `"not_applicable_non_generative"` (embedding/reranking) with `receipt=None`.
- **Unmigrated Direct SDK Callers:** Existing `DeepInfraLLMClient`, `DeepInfraEmbeddingClient`, `EmbeddingGenerator`, 10 direct `AsyncOpenAI` files, LangChain `ChatOpenAI`, and raw `httpx.AsyncClient` callers are untouched in Stage 3.1 and remain migration targets for Stages 3.2+.
- **No Content Scanning of Image Pixels:** `VisionOCRRequest` governs policy authorization of raw image egress and sanitizes text metadata/instructions; OCR/pixel-level PII detection before external transmission is out of scope for Stage 3.1.
