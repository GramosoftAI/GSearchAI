# Privacy Gateway Deployment, Key Management & Rollback Runbook (Phase 7)

## 1. Mandatory Database Role Separation (PostgreSQL RLS)

Before enabling `PRIVACY_GATEWAY_PERSISTENT_MAPPINGS_ENABLED=true`:

1. Configure **two distinct PostgreSQL roles**:
   - **Migration role (`POSTGRES_MIGRATION_USER`)**: Used strictly for Alembic schema migrations (`alembic upgrade head`).
   - **Application runtime role (`POSTGRES_USER`)**: Must be created with `NOSUPERUSER NOBYPASSRLS NOINHERIT` (or non-owner role without bypass privileges).
2. Enable startup verification:
   ```env
   POSTGRES_USER=<runtime_non_superuser>
   POSTGRES_PASSWORD=<runtime_password>
   POSTGRES_MIGRATION_USER=<migration_user>
   POSTGRES_MIGRATION_PASSWORD=<migration_password>
   POSTGRES_APP_ROLE=<runtime_non_superuser>
   POSTGRES_REQUIRE_NON_SUPERUSER=true
   ```
3. Startup (`app/core/database.py`) validates both `relrowsecurity` and `relforcerowsecurity` across all 5 Privacy Gateway tables (`privacy_policies`, `privacy_policy_versions`, `privacy_mapping_sessions`, `privacy_mapping_entries`, `privacy_audit_events`).

## 2. Envelope Encryption & Key Rotation

1. Configure dedicated encryption keys separate from JWT signing secrets:
   - `PRIVACY_GATEWAY_MASTER_KEY` / key-ring entries (`PRIVACY_GATEWAY_KEYS_JSON`) + active `PRIVACY_GATEWAY_ACTIVE_KEY_ID`.
   - Keys are derived via HKDF-SHA256 (`purpose="privacy-mapping-kek"` vs `purpose="privacy-provenance-hmac"`).
2. **Zero-Downtime Key Rotation**:
   - Add the new key version to the configured key-ring while retaining older read keys.
   - Update `PRIVACY_GATEWAY_ACTIVE_KEY_ID` to the new key ID.
   - Trigger `PersistentMappingRepository.rotate_session_keys()` in bounded batches to re-wrap active session DEKs without re-exposing plaintext PII.
3. **Expired Mapping Cleanup**:
   - Schedule `POST /api/v1/privacy-gateway/mappings/cleanup-expired` (or background cleanup job) to purge expired mapping entries and sessions in bounded batches (`cleanup_batch_size`, default `500`).

## 3. Fail-Closed Guarantees & Incident Response

- `fail_closed=True` and `enforce_secret_redaction=True` are mandatory invariants.
- **Never** disable `PRIVACY_GATEWAY_ENABLED` to bypass egress sanitization; disabling the gateway fails closed (`PrivacyConfigurationError`) and halts external AI dispatch.
- Every outbound AI provider call (DeepInfra, OpenAI-compatible SDK clients, LangChain `ChatOpenAI` wrapper, Memory service, DB KB, NEW_DB, RAG, Instant PDF, Embed, Gdocz OCR, external URL scrapers) must carry a validated `PrivacyRequestContext` and emit a cryptographic `TrustedOutputReceipt` bound to request/tenant/user/session/agent/provider/model/hashes.
- Telemetry (`PrivacyLogFilter`, `sanitize_telemetry_text`, `AppErrorLog`, `AnalyticsQueryLog`, Langfuse `make_langfuse_mask`) automatically strips credentials and PII from logs, traces, and analytics DB rows.

## 4. Rollback Procedure

1. If an unexpected false-positive policy blocks production workflows:
   - Adjust tenant-level entity policy rules (`PATCH /api/v1/privacy-gateway/policies/{id}`) to `MASK` or narrow `entity_type`/`source_module` scope without touching mandatory `SECRET` floor rules.
   - Review `GET /api/v1/privacy-gateway/audit-events` for blocked/denied counts and `policy_id`/`policy_version`.
2. If an application release introduces a context-propagation regression on a newly migrated endpoint:
   - Roll back the application container image to the previous verified tag cleanly while keeping Alembic revisions intact (do **not** downgrade PostgreSQL RLS tables in live production).
   - Never inject synthetic fallback identities (`"default"`, `"system"`, random user UUIDs) to work around `EgressContextValidationError`.
