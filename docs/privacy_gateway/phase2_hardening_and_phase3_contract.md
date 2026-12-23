# Phase 2 Security Hardening & Phase 3 Integration Contract

This document defines the hardened Phase 2 database security posture and the required trusted-output provenance contract that Phase 3 provider adapters must satisfy before any persistent restoration (`PrivacyGateway.restore_async`) can execute.

---

## 1. Phase 3 Provider Adapter Trusted Output Receipt Contract

### Security Rationale & Phase 2 Trust-Boundary Limitation
Cryptographic HMAC signing alone proves *integrity under a key* — it does **not** prove external LLM provenance if arbitrary callers can supply text directly into receipt issuance or `PrivacyGateway.bind_restoration_output()`.

> **Important Production-Readiness Limitation (Pre-Phase 3):**
> `_InternalProviderOutputReceiptIssuer` in `app/modules/privacy_gateway/provenance.py` is **internal cryptographic scaffolding only** (intentionally omitted from `app.modules.privacy_gateway.__all__` and protected against public import). The receipt contract is **not production-usable as autonomous proof of external LLM provenance until Phase 3** implements the Universal AI Provider Adapters and enforces the trusted external-response boundary in code. Until Phase 3 exists, persistent mappings remain disabled by default (`persistent_mappings_enabled = False`).

Accordingly, persistent restoration enforces a **two-boundary provenance chain**:

1. **Sanitization Binding (`SanitizationResult`)**:
   - `PrivacyGateway.sanitize()` / `sanitize_async()` records `input_text_sha256` (raw input digest), `sanitized_text_sha256` (outbound sanitized payload digest), and `issued_placeholders` (non-secret placeholders freshly allocated in that request).
   - Untrusted placeholders detected in inbound user messages are quarantined (`entry.is_replayed = True`) and excluded from `issued_placeholders`.

2. **Internal Provider Adapter Boundary (`_InternalProviderOutputReceiptIssuer` → `TrustedOutputReceipt`)**:
   - **Internal capability only (`app/modules/privacy_gateway/provenance.py`, `__all__ = []`)** — **not** exported from `app.modules.privacy_gateway`.
   - Routes, user-facing services, RAG/Instant PDF/DB KB callers, and general application code must **never** import `provenance` or mint receipts (Phase 3 static/AST and runtime bypass guards enforce zero imports of `provenance` outside `app/modules/privacy_gateway/gateway/`).
   - In Phase 3, receipts may be issued **only** immediately after receiving and validating a real external AI provider response, using the exact outbound sanitized request transmitted to the provider and the exact returned provider response:
     - `receipt_id`, `request_id`, `tenant_id`, `user_id`, `session_id`, `agent_id`
     - `provider_id` (validated external provider identifier; reserved untrusted labels such as `"user"`, `"user_input"`, `"client"`, `"human"`, `"untrusted"` are rejected fail-closed)
     - `model_id` and optional `provider_response_id`
     - `source_channel == "provider_adapter_response"`
     - `input_sanitized_sha256` (must match the exact sanitized outbound payload transmitted to the external provider)
     - `output_sha256` (SHA-256 of the raw completion received from the external provider)
     - `issued_at`, `expires_at` (`provider_receipt_max_age_seconds`, default 300 s), `key_id`, `receipt_hmac`
   - `_InternalProviderOutputReceiptIssuer.issue_receipt()` fails closed if:
     - `_capability` is missing/invalid,
     - `sent_sanitized_text` does not hash to `sanitization.sanitized_text_sha256`, or
     - `provider_output_text` matches `sanitization.input_text_sha256` while `sanitization.has_sensitive_data` is true (blocking raw unsanitized input passthrough).
   - **Key Separation Recommendation**: In multi-service deployments, configure `PRIVACY_GATEWAY_PROVIDER_RECEIPT_KEY` so `provider_receipt_key` is isolated inside the Phase 3 provider-adapter tier and domain-separated from `master_key` (`privacy_gateway_master_key`).

3. **Gateway Binding (`PrivacyGateway.bind_restoration_output()`) → `TrustedRestorationPayload`**:
   - Accepts **only** `receipt: TrustedOutputReceipt` alongside `output_text`, `sanitization`, and `context`.
   - Fails closed with `PrivacyRestorationError` if `receipt` is missing, is a bare string, has a non-provider `source_channel`, is expired, fails scope/digest matching, matches raw unsanitized sensitive input, or fails `EnvelopeCryptoService.verify_provider_output_receipt()`.
   - Mints a single canonical `TrustedRestorationPayload` embedding all receipt provenance fields under a secondary gateway HMAC attestation (`attestation_hmac`).

4. **Authorization Gate (`UnmaskAuthorizer.restore_from_db()`)**:
   - Rejects bare strings and non-`TrustedRestorationPayload` objects immediately (auditing `"untrusted_restoration_payload"` via an isolated committed transaction).
   - Verifies **both** the embedded `TrustedOutputReceipt` (`verify_provider_output_receipt()` + `receipt_expires_at > now`) **and** `verify_restoration_payload()`, followed by `attested_placeholders`, default-deny callback authorization, authenticated principal checks, entry/session scope checks, `is_replayed == False`, `is_revoked == False`, TTL expiry, and AES-256-GCM AAD decryption.

### Required Phase 3 Integration Pattern (Reference Only — Not Yet Implemented)
```text
1. san_res, scope = await gateway.sanitize_async(prompt, db=db, context=ctx)
2. provider_raw = await universal_provider_client.invoke(san_res.sanitized_text, ...)
3. receipt = provider_receipt_issuer.issue_receipt(
       sanitization=san_res,
       context=ctx,
       provider_id="deepinfra",
       model_id=model_name,
       sent_sanitized_text=san_res.sanitized_text,
       provider_output_text=provider_raw,
       provider_response_id=provider_resp_id,
   )
4. attested_payload = gateway.bind_restoration_output(
       provider_raw,
       sanitization=san_res,
       receipt=receipt,
       context=ctx,
   )
5. restored = await gateway.restore_async(attested_payload, db=db, context=ctx, authorizer=..., principal=...)
```
*(Internal adapter instantiation of `_InternalProviderOutputReceiptIssuer` is restricted strictly to the Phase 3 provider-adapter package, executed only after validating an actual external provider response, and enforced by Phase 3 bypass checks. This contract is not production-usable until Phase 3 adapters exist.)*

---

## 2. Mandatory Runtime PostgreSQL Role Separation & Audit Append-Only Controls

### Role Separation Architecture
PostgreSQL superusers and roles with `BYPASSRLS` unconditionally bypass PostgreSQL Row-Level Security policies (even with `FORCE ROW LEVEL SECURITY`). Therefore, GSearchAI **must** separate:

1. **Runtime Application Role (`POSTGRES_USER`)**:
   - **Mandatory flags:** `NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE NOINHERIT`
   - Used by FastAPI, ARQ workers, and async pooling (`app/core/database.py`).
   - Subject to `FORCE ROW LEVEL SECURITY` on all five `privacy_*` tables and transaction-local tenant binding (`set_config('app.current_tenant', :tid, true)`).

2. **Privileged Schema Migration Role (`POSTGRES_MIGRATION_USER`)**:
   - Used exclusively for offline/deployment `alembic upgrade` / `downgrade` (`migrations/env.py` automatically prefers `POSTGRES_MIGRATION_USER` / `POSTGRES_MIGRATION_PASSWORD` when set, falling back to `POSTGRES_USER` / `POSTGRES_PASSWORD`).
   - Must **never** be configured as the FastAPI runtime credential in production.

### Reference Provisioning & Least-Privilege SQL
```sql
-- 1. Create dedicated migration/owner role (used ONLY by Alembic during deployments)
CREATE ROLE gsearch_migrator WITH LOGIN PASSWORD '<STRONG_MIGRATION_PW>' NOSUPERUSER CREATEDB;

-- 2. Create locked-down runtime role (mandatory NOSUPERUSER NOBYPASSRLS)
CREATE ROLE gsearch_app WITH LOGIN PASSWORD '<STRONG_RUNTIME_PW>'
    NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE NOINHERIT;

-- 3. Restrict table privileges on Privacy Gateway tables
--    (Also automated via `app.core.database.restrict_privacy_table_privileges(conn, 'gsearch_app')`
--    or by setting POSTGRES_APP_ROLE=gsearch_app when running Alembic migration d8e9f0a1b2c3.)
GRANT USAGE ON SCHEMA public TO gsearch_app;
GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE
    privacy_policies,
    privacy_policy_versions,
    privacy_mapping_sessions,
    privacy_mapping_entries
TO gsearch_app;

REVOKE ALL ON TABLE privacy_audit_events FROM PUBLIC;
REVOKE ALL ON TABLE privacy_audit_events FROM gsearch_app;
GRANT SELECT, INSERT ON TABLE privacy_audit_events TO gsearch_app;
```

### Append-Only DB Guarantees on `privacy_audit_events`
`privacy_audit_events` enforces defense in depth across **three independent layers**:
1. **Least-Privilege Grants**: `gsearch_app` holds only `SELECT` and `INSERT` (no `UPDATE`, `DELETE`, or `TRUNCATE`).
2. **RLS Command Policies**: `FORCE ROW LEVEL SECURITY` with only `FOR SELECT` (`privacy_audit_events_tenant_select`) and `FOR INSERT` (`privacy_audit_events_tenant_insert`).
3. **Statement-Level PostgreSQL Triggers**: Both `trg_privacy_audit_events_append_only` (`BEFORE UPDATE OR DELETE`) and `trg_privacy_audit_events_no_truncate` (`BEFORE TRUNCATE`) execute `pgw_reject_audit_mutation()`, raising SQLSTATE `insufficient_privilege` even for privileged table owners or superusers.

### Startup Verification (`verify_runtime_database_role`) & Pre-Rollout Environment Config
`app/core/database.py` exposes `verify_runtime_database_role(conn=None, strict=None)` (invoked automatically by `verify_rls_enabled()`):
- Inspects `pg_roles` (`rolsuper`, `rolbypassrls`) for `current_user`.
- Always emits a `CRITICAL` diagnostic message when an unsafe `SUPERUSER` or `BYPASSRLS` runtime role is detected (without altering production credentials or weakening RLS).
- `postgres_require_non_superuser` defaults to `False` for local developer compatibility; production with `privacy_gateway_persistent_mappings_enabled=True` enforces strict failure automatically.
- **Operational requirement before enabling persistent mappings in any environment (including staging/UAT):** configure all six environment variables explicitly so runtime enforcement cannot be bypassed:
```env
POSTGRES_USER=your_runtime_non_superuser
POSTGRES_PASSWORD=your_runtime_password
POSTGRES_MIGRATION_USER=your_migration_user
POSTGRES_MIGRATION_PASSWORD=your_migration_password
POSTGRES_APP_ROLE=your_runtime_non_superuser
POSTGRES_REQUIRE_NON_SUPERUSER=true
```
Where `POSTGRES_USER` / `POSTGRES_APP_ROLE` is a `NOSUPERUSER NOBYPASSRLS` role used for FastAPI/worker runtime queries, and `POSTGRES_MIGRATION_USER` is a separate privileged role used exclusively for Alembic migrations.

### Destructive Migration Rollback Note
Running `alembic downgrade c7f8a9b0c1d2` drops all five `privacy_*` tables, policies, triggers, and stored encrypted mappings/audit logs. Treat downgrade as destructive and complete a verified retention backup before rolling back schema revision `d8e9f0a1b2c3`.
