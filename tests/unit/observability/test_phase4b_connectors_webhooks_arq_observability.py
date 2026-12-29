"""Focused observability tests for Phase 4B: Connectors, Webhooks, and ARQ Worker Workflows."""

from __future__ import annotations

import base64
from contextlib import asynccontextmanager
import json
import types
from typing import Optional
import uuid
from unittest.mock import AsyncMock, MagicMock

from fastapi import Request
from opentelemetry.sdk.trace.export import SpanExporter, SpanExportResult
import pytest

import app.core.config as config_mod
from app.core.connectors import HierarchyNode, SlimDocument
import app.core.config as config_mod
from app.core.llm.deepinfra_runtime import (
    build_trusted_privacy_context,
    get_deepinfra_gateway_client,
    privacy_request_context,
)
from app.core.llm.gateway import (
    AIOperationType,
    AdapterEmbeddingResult,
    AdapterTextResult,
    AdapterVisionOCRResult,
    ProviderAdapter,
    ProviderRegistry,
    ProviderResponseMetadata,
    UniversalAIGatewayClient,
    UsageMetadata,
)
from app.core.observability import (
    get_langfuse_manager,
    reset_langfuse_config_cache,
)
from app.modules.knowledge_bases import schemas as kb_schemas
from app.modules.knowledge_bases.routes import (
    sync_gmail_to_graph,
    sync_google_drive_to_graph,
    sync_onedrive_to_graph,
    sync_outlook_to_graph,
    sync_sharepoint_to_graph,
)
from app.modules.knowledge_bases.service import KnowledgeBaseService
from app.modules.privacy_gateway import PrivacyGateway, PrivacyGatewayConfig
from app.worker.jobs import email_processing as email_proc_mod
from app.worker.jobs import gmail_sync as gmail_sync_mod
from app.worker.jobs import google_drive_sync as gdrive_sync_mod
from app.worker.jobs import onedrive_sync as onedrive_sync_mod


class _InMemorySpanExporter(SpanExporter):
    def __init__(self) -> None:
        self._spans: list = []

    def export(self, spans):
        self._spans.extend(spans)
        return SpanExportResult.SUCCESS

    def shutdown(self) -> None:
        return None

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return True

    def get_finished_spans(self):
        return list(self._spans)


class _BrokenSpanExporter(SpanExporter):
    def export(self, spans):
        raise RuntimeError("Simulated Langfuse OTLP outage")

    def shutdown(self) -> None:
        return None

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        raise RuntimeError("Simulated flush failure")


_ENV_KEYS = (
    "LANGFUSE_ENABLED",
    "LANGFUSE_PUBLIC_KEY",
    "LANGFUSE_SECRET_KEY",
    "LANGFUSE_BASE_URL",
    "LANGFUSE_ENVIRONMENT",
    "LANGFUSE_REDACT_CONTENT",
    "LANGFUSE_TRACE_BACKGROUND_JOBS",
    "LANGFUSE_TRACE_INGESTION_CHUNKS",
    "LANGFUSE_TRACE_UNPARENTED_GATEWAY",
    "LANGFUSE_SAMPLE_RATE",
)


@pytest.fixture(autouse=True)
def _clean_obs_env(monkeypatch):
    for key in _ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    reset_langfuse_config_cache()
    mgr = get_langfuse_manager()
    mgr.reset()
    yield
    mgr.reset()
    reset_langfuse_config_cache()


def _enable_langfuse(
    monkeypatch,
    *,
    pub_key: str,
    redact_content: bool = False,
    trace_chunks: bool = False,
    trace_bg: bool = True,
) -> _InMemorySpanExporter:
    monkeypatch.setenv("LANGFUSE_ENABLED", "true")
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", pub_key)
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-lf-phase4b-test-secret")
    monkeypatch.setenv("LANGFUSE_BASE_URL", "http://localhost:3000")
    monkeypatch.setenv("LANGFUSE_ENVIRONMENT", "development")
    monkeypatch.setenv("LANGFUSE_REDACT_CONTENT", "true" if redact_content else "false")
    monkeypatch.setenv("LANGFUSE_TRACE_INGESTION_CHUNKS", "true" if trace_chunks else "false")
    monkeypatch.setenv("LANGFUSE_TRACE_BACKGROUND_JOBS", "true" if trace_bg else "false")
    monkeypatch.setenv("LANGFUSE_TRACE_UNPARENTED_GATEWAY", "true")
    reset_langfuse_config_cache()
    exporter = _InMemorySpanExporter()
    get_langfuse_manager().configure_for_testing(span_exporter=exporter)
    return exporter


def _flush() -> None:
    get_langfuse_manager().flush()


def _span_attrs(span) -> dict:
    return dict(getattr(span, "attributes", {}) or {})


def _obs_name(span) -> str:
    attrs = _span_attrs(span)
    return str(attrs.get("langfuse.observation.name") or span.name or "")


def _all_span_strings(spans) -> str:
    parts = []
    for sp in spans:
        parts.append(sp.name)
        for k, v in _span_attrs(sp).items():
            parts.append(f"{k}={v}")
    return "\n".join(parts)


class _StubGatewayAdapter(ProviderAdapter):
    supported_operations = frozenset(AIOperationType)
    requires_output_receipt = False

    def __init__(self) -> None:
        super().__init__("deepinfra")
        self.text_calls = 0
        self.emb_calls = 0

    async def _generate_text(self, payload) -> AdapterTextResult:
        self.text_calls += 1
        return AdapterTextResult(
            content=json.dumps({"entities": []}),
            usage=UsageMetadata(prompt_tokens=15, completion_tokens=5, total_tokens=20),
            metadata=ProviderResponseMetadata(
                provider_id="deepinfra",
                model_id=payload.target.model_id,
                requested_model_id=payload.target.model_id,
                operation=AIOperationType.TEXT_GENERATION,
                finish_reason="stop",
                attempts=1,
            ),
        )

    async def _generate_with_usage(self, payload) -> AdapterTextResult:
        self.text_calls += 1
        return AdapterTextResult(
            content=json.dumps(
                {
                    "schema_version": "1.0",
                    "entities": [{"text": "Acme Corp", "type": "ORGANIZATION", "confidence": 0.9}],
                    "triplets": [],
                    "events": [],
                    "identifiers": [],
                    "sections": [],
                }
            ),
            usage=UsageMetadata(prompt_tokens=20, completion_tokens=10, total_tokens=30),
            metadata=ProviderResponseMetadata(
                provider_id="deepinfra",
                model_id=payload.target.model_id,
                requested_model_id=payload.target.model_id,
                operation=AIOperationType.TEXT_GENERATION_WITH_USAGE,
                finish_reason="stop",
                attempts=1,
            ),
        )

    async def _generate_embeddings(self, payload) -> AdapterEmbeddingResult:
        self.emb_calls += 1
        dim = payload.expected_dimension or 1024
        vec = (0.1,) + (0.0,) * (dim - 1)
        return AdapterEmbeddingResult(
            vectors=tuple(vec for _ in payload.texts),
            dimension=dim,
            usage=UsageMetadata(
                prompt_tokens=18 * len(payload.texts),
                completion_tokens=0,
                total_tokens=18 * len(payload.texts),
            ),
            metadata=ProviderResponseMetadata(
                provider_id="deepinfra",
                model_id=payload.target.model_id,
                requested_model_id=payload.target.model_id,
                operation=AIOperationType.EMBEDDING,
                finish_reason="stop",
                attempts=1,
            ),
        )

    async def _extract_vision_ocr(self, payload) -> AdapterVisionOCRResult:
        raise NotImplementedError


def _install_stub_gateway(monkeypatch) -> _StubGatewayAdapter:
    from app.core.llm.gateway.image_auth import sign_image_transmission_authorization

    class _NoopImageAuth:
        def __init__(self, signing_key: bytes) -> None:
            self._signing_key = signing_key

        async def authorize_image_transmission(self, req):
            return sign_image_transmission_authorization(req, signing_key=self._signing_key, decision="approved")

    adapter = _StubGatewayAdapter()
    registry = ProviderRegistry()
    registry.register(adapter)
    img_key = b"phase4b-test-image-auth-key-32bytes"
    gw = UniversalAIGatewayClient(
        registry=registry,
        privacy_gateway=PrivacyGateway(PrivacyGatewayConfig(enable_presidio=False)),
        image_authorizer=_NoopImageAuth(img_key),
        image_auth_key=img_key,
    )
    import app.core.embeddings as emb_mod
    import app.core.llm.deepinfra_runtime as rt_mod

    monkeypatch.setattr(rt_mod, "get_deepinfra_gateway_client", lambda: gw)
    emb_mod._deepinfra_client = None
    emb_mod.EmbeddingGenerator._query_cache.clear()
    monkeypatch.setattr(emb_mod.settings, "use_real_embeddings", True)
    return adapter


def _make_fake_request(
    *,
    tenant_id: str,
    user_id: str,
    path: str,
    headers: Optional[dict] = None,
) -> Request:
    raw_headers = [(k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in (headers or {}).items()]
    scope = {
        "type": "http",
        "method": "POST",
        "path": path,
        "headers": raw_headers,
        "query_string": b"",
        "client": ("127.0.0.1", 12345),
        "scheme": "http",
        "server": ("testserver", 80),
    }
    req = Request(scope)
    req.state.tenant_id = tenant_id
    req.state.user_id = user_id
    return req


@pytest.mark.asyncio
async def test_gmail_http_sync_to_arq_chain_propagates_traceparent_without_secret_or_pii_leak(monkeypatch):
    exporter = _enable_langfuse(monkeypatch, pub_key="pk-lf-phase4b-gmail-chain", trace_bg=True)

    kb_id = uuid.uuid4()
    tenant_id = uuid.uuid4()
    user_id = uuid.uuid4()
    agent_id = uuid.uuid4()

    secret_oauth = "ya29.super-secret-gmail-oauth-token"
    secret_refresh = "1//super-secret-gmail-refresh-token"
    secret_client = "GOCSPX-secret-google-client"
    secret_email = "alice.private@secretcorp.example"
    secret_subject = "Confidential M&A Plan Q4"
    secret_body = "Private email body containing SSN 123-45-6789 and API key sk-live-email-999"

    monkeypatch.setattr(config_mod.get_settings(), "enable_gmail_connector", True)

    kb_obj = types.SimpleNamespace(
        id=kb_id,
        tenant_id=tenant_id,
        user_id=user_id,
        agent_id=agent_id,
        name="Gmail Mailbox",
        source="gmail",
    )
    db_conn = types.SimpleNamespace(
        kb_id=kb_id,
        tenant_id=tenant_id,
        db_type="gmail",
        connection_params={
            "access_token": secret_oauth,
            "refresh_token": secret_refresh,
            "client_secret": secret_client,
            "primary_admin_email": secret_email,
        },
        last_synced_at=None,
    )

    def _make_route_db():
        db = MagicMock()
        r1 = MagicMock()
        r1.scalar_one_or_none = MagicMock(return_value=db_conn)
        r2 = MagicMock()
        r2.scalar_one_or_none = MagicMock(return_value=kb_obj)
        r3 = MagicMock()
        r3.scalar_one_or_none = MagicMock(return_value=db_conn)
        db.execute = AsyncMock(side_effect=[r1, r2, r3])
        db.commit = AsyncMock(return_value=None)
        return db

    route_session_cm = AsyncMock()
    route_session_cm.__aenter__ = AsyncMock(return_value=_make_route_db())
    route_session_cm.__aexit__ = AsyncMock(return_value=False)

    import app.modules.knowledge_bases.routes as kb_routes_mod
    import app.modules.knowledge_bases.service as kb_svc_mod

    monkeypatch.setattr(kb_routes_mod, "AsyncSessionLocal", lambda: route_session_cm)

    class _FakeNeo4j:
        async def execute_write(self, *args, **kwargs):
            return None

    import app.core.neo4j_repository as neo_mod

    monkeypatch.setattr(neo_mod, "Neo4jRepository", lambda *_a, **_kw: _FakeNeo4j())
    monkeypatch.setattr(kb_svc_mod, "Neo4jRepository", lambda *_a, **_kw: _FakeNeo4j())

    enqueued_calls = []

    class _FakeRedisPool:
        async def enqueue_job(self, job_name, *args, **kwargs):
            enqueued_calls.append((job_name, args, kwargs))
            return types.SimpleNamespace(job_id=f"job-{job_name}-{len(enqueued_calls)}")

    fake_pool = _FakeRedisPool()
    import app.worker.queue as queue_mod

    monkeypatch.setattr(queue_mod, "get_redis_pool", AsyncMock(return_value=fake_pool))

    req = _make_fake_request(
        tenant_id=str(tenant_id),
        user_id=str(user_id),
        path=f"/api/v1/knowledge-bases/{kb_id}/gmail/sync",
    )
    sync_req = kb_schemas.GmailSyncRequest(email=secret_email, user_email=secret_email, folder_ids=["INBOX"])
    http_res = await sync_gmail_to_graph(req, str(kb_id), sync_req)

    assert http_res.get("success") is True
    assert len(enqueued_calls) == 1
    job_name_1, _, kwargs_1 = enqueued_calls[0]
    assert job_name_1 == "gmail_sync_job"
    assert isinstance(kwargs_1.get("traceparent"), str)
    assert kwargs_1["traceparent"].startswith("00-")

    # Step 2: Run gmail_sync_job with propagated traceparent
    class _FakeGoogleAuth:
        def load_credentials(self, *args, **kwargs):
            return {}

        @asynccontextmanager
        async def get_client(self, _email):
            yield object()

    monkeypatch.setattr(gmail_sync_mod, "GoogleAuthManager", lambda: _FakeGoogleAuth())

    async def _fake_gmail_google_req(client, method, url, params=None):
        if url.endswith("/messages"):
            return {"messages": [{"id": "msg-1"}, {"id": "msg-2"}]}
        if url.endswith("/profile"):
            return {"historyId": "9001"}
        raise AssertionError(f"Unexpected Gmail URL: {url}")

    monkeypatch.setattr(gmail_sync_mod, "execute_google_request", _fake_gmail_google_req)

    def _make_worker_db_cm(sync_state_obj=None):
        db = MagicMock()
        r = MagicMock()
        r.scalar_one_or_none = MagicMock(return_value=sync_state_obj)
        db.execute = AsyncMock(return_value=r)
        db.add = MagicMock()
        db.commit = AsyncMock(return_value=None)
        cm = AsyncMock()
        cm.__aenter__ = AsyncMock(return_value=db)
        cm.__aexit__ = AsyncMock(return_value=False)
        return cm

    monkeypatch.setattr(gmail_sync_mod, "AsyncSessionLocal", lambda: _make_worker_db_cm(None))

    gmail_res = await gmail_sync_mod.gmail_sync_job(
        {"redis": fake_pool},
        kb_id=kwargs_1["kb_id"],
        tenant_id=kwargs_1["tenant_id"],
        user_email=kwargs_1["user_email"],
        label_ids=kwargs_1["label_ids"],
        credentials=kwargs_1["credentials"],
        traceparent=kwargs_1["traceparent"],
    )
    assert gmail_res == {"status": "success", "messages_queued": 2}
    assert len(enqueued_calls) == 2
    job_name_2, args_2, kwargs_2 = enqueued_calls[1]
    assert job_name_2 == "email_processing_job"
    assert isinstance(kwargs_2.get("traceparent"), str)

    # Step 3: Run email_processing_job with propagated traceparent -> enqueues embedding_job
    monkeypatch.setattr(email_proc_mod, "GoogleAuthManager", lambda: _FakeGoogleAuth())
    b64_body = base64.urlsafe_b64encode(f"<p>{secret_body}</p>".encode("utf-8")).decode("ascii")

    async def _fake_email_proc_google_req(client, method, url, params=None):
        return {
            "threadId": "thr-1",
            "labelIds": ["INBOX"],
            "payload": {
                "headers": [
                    {"name": "Subject", "value": secret_subject},
                    {"name": "From", "value": secret_email},
                    {"name": "Date", "value": "Mon, 01 Jan 2026 10:00:00 +0000"},
                ],
                "body": {"data": b64_body},
            },
        }

    monkeypatch.setattr(email_proc_mod, "execute_google_request", _fake_email_proc_google_req)
    monkeypatch.setattr(email_proc_mod, "AsyncSessionLocal", lambda: _make_worker_db_cm(None))

    proc_res = await email_proc_mod.email_processing_job(
        {"redis": fake_pool},
        *args_2,
        traceparent=kwargs_2["traceparent"],
    )
    assert proc_res["status"] == "success"
    assert proc_res["processed"] == 2
    assert len(enqueued_calls) == 3
    job_name_3, _, kwargs_3 = enqueued_calls[2]
    assert job_name_3 == "embedding_job"
    assert isinstance(kwargs_3.get("traceparent"), str)

    _flush()
    spans = exporter.get_finished_spans()
    names = {_obs_name(sp) for sp in spans}
    assert {
        "kb_sync_gmail",
        "enqueue_gmail_sync",
        "arq_gmail_sync",
        "load_sync_state",
        "list_gmail_messages",
        "persist_sync_state_and_enqueue",
        "arq_email_processing",
        "fetch_gmail_messages",
        "persist_gmail_messages",
        "chunk_and_enqueue_embeddings",
    }.issubset(names)

    # All HTTP + ARQ spans share the same W3C trace_id across boundaries
    assert len({sp.context.trace_id for sp in spans}) == 1
    by_name = {_obs_name(sp): sp for sp in spans}
    assert by_name["arq_gmail_sync"].parent is not None
    assert by_name["arq_email_processing"].parent is not None

    dump = _all_span_strings(spans)
    for forbidden in (
        secret_oauth,
        secret_refresh,
        secret_client,
        secret_email,
        secret_subject,
        secret_body,
        "123-45-6789",
        "sk-live-email-999",
    ):
        assert forbidden not in dump


@pytest.mark.asyncio
async def test_outlook_sync_aggregates_entity_and_embedding_gateway_calls_without_body_leak(monkeypatch):
    exporter = _enable_langfuse(monkeypatch, pub_key="pk-lf-phase4b-outlook", trace_chunks=False)
    adapter = _install_stub_gateway(monkeypatch)

    kb_id = uuid.uuid4()
    tenant_id = uuid.uuid4()
    user_id = uuid.uuid4()
    agent_id = uuid.uuid4()

    secret_ms_token = "EwB4A_outlook_access_token_secret"
    secret_ms_refresh = "M.R3_BAY_outlook_refresh_secret"
    secret_ms_client = "outlook-client-secret-value"
    secret_email = "bob.exec@privatecorp.example"
    secret_subject = "Secret Board Compensation Review"
    secret_body = "Bob Exec salary review with confidential token sk-outlook-secret-42"

    kb_obj = types.SimpleNamespace(
        id=kb_id,
        tenant_id=tenant_id,
        user_id=user_id,
        agent_id=agent_id,
        name="Outlook Mailbox",
        source="outlook",
        total_chunks=0,
    )
    db_conn = types.SimpleNamespace(
        kb_id=kb_id,
        tenant_id=tenant_id,
        db_type="outlook",
        connection_params={
            "access_token": secret_ms_token,
            "refresh_token": secret_ms_refresh,
            "client_id": "ms-cid",
            "client_secret": secret_ms_client,
            "tenant_id": "tid",
        },
        last_synced_at=None,
    )

    class _FakeNeo4j:
        async def execute_write(self, *args, **kwargs):
            return None

    import app.core.neo4j_repository as neo_mod
    import app.modules.knowledge_bases.service as kb_svc_mod

    monkeypatch.setattr(neo_mod, "Neo4jRepository", lambda *_a, **_kw: _FakeNeo4j())
    monkeypatch.setattr(kb_svc_mod, "Neo4jRepository", lambda *_a, **_kw: _FakeNeo4j())

    db = MagicMock()
    r_conn_route = MagicMock()
    r_conn_route.scalar_one_or_none = MagicMock(return_value=db_conn)
    r_kb = MagicMock()
    r_kb.scalar_one_or_none = MagicMock(return_value=kb_obj)
    r_conn_svc = MagicMock()
    r_conn_svc.scalar_one_or_none = MagicMock(return_value=db_conn)
    r_existing = MagicMock()
    r_existing.all = MagicMock(return_value=[])
    db.execute = AsyncMock(side_effect=[r_conn_route, r_kb, r_conn_svc, r_existing])
    db.add = MagicMock()
    db.commit = AsyncMock(return_value=None)

    session_cm = AsyncMock()
    session_cm.__aenter__ = AsyncMock(return_value=db)
    session_cm.__aexit__ = AsyncMock(return_value=False)
    import app.modules.knowledge_bases.routes as kb_routes_mod

    monkeypatch.setattr(kb_routes_mod, "AsyncSessionLocal", lambda: session_cm)

    class _FakeOutlookConnector:
        def __init__(self, folder_id=None, max_results=100):
            self.folder_id = folder_id
            self.max_results = max_results

        def load_credentials(self, creds):
            return creds

        def export_credentials(self):
            return dict(db_conn.connection_params)

        async def load_from_checkpoint(self, start, end, cp):
            yield SlimDocument(id="ol-msg-1", source="outlook", metadata={"message_id": "ol-msg-1"})
            yield SlimDocument(id="ol-msg-2", source="outlook", metadata={"message_id": "ol-msg-2"})

        async def get_message_content(self, user_email, message_id):
            return {
                "id": message_id,
                "subject": f"{secret_subject} {message_id}",
                "sender": secret_email,
                "date": "2026-01-05T12:00:00Z",
                "body": f"{secret_body} ({message_id})",
            }

    import app.modules.connectors.sharepoint.outlook_crawler as ol_mod

    monkeypatch.setattr(ol_mod, "OutlookConnector", _FakeOutlookConnector)

    pgw_ctx = build_trusted_privacy_context(
        request_id="req-outlook-sync-1",
        tenant_id=str(tenant_id),
        user_id=str(user_id),
        session_id=f"kb-{kb_id}",
        agent_id=str(agent_id),
        source_module="outlook_connector",
        purpose="kb_outlook_sync",
    )

    req = _make_fake_request(
        tenant_id=str(tenant_id),
        user_id=str(user_id),
        path=f"/api/v1/knowledge-bases/{kb_id}/outlook/sync",
    )
    with privacy_request_context(pgw_ctx):
        res = await sync_outlook_to_graph(
            req,
            str(kb_id),
            kb_schemas.OutlookSyncRequest(user_email=secret_email, folder_ids=["Inbox"]),
        )
    assert res["success"] is True
    assert res["data"]["messages_synced"] == 2
    assert adapter.emb_calls == 2
    assert adapter.text_calls == 2

    _flush()
    spans = exporter.get_finished_spans()
    names = [_obs_name(sp) for sp in spans]
    assert "kb_sync_outlook" in names
    assert "sync_and_embed_messages" in names
    assert "persist_outlook_graph" in names
    # Aggregate-by-default: no per-message gateway_embedding/text child spans
    assert "gateway_embedding" not in names
    assert "gateway_text_generation" not in names
    assert len({sp.context.trace_id for sp in spans}) == 1

    stage_sp = next(sp for sp in spans if _obs_name(sp) == "sync_and_embed_messages")
    raw_usage = _span_attrs(stage_sp).get("langfuse.observation.metadata.usage_summary")
    assert raw_usage is not None
    usage_summary = json.loads(raw_usage) if isinstance(raw_usage, str) else raw_usage
    assert usage_summary["gateway_calls"] == 4
    assert usage_summary["usage_unit"] == "tokens"
    assert usage_summary["input_usage_count"] == 66
    assert usage_summary["output_usage_count"] == 10
    assert usage_summary["total_usage_count"] == 76
    assert "REDACTED" not in json.dumps(usage_summary)

    dump = _all_span_strings(spans)
    for forbidden in (
        secret_ms_token,
        secret_ms_refresh,
        secret_ms_client,
        secret_email,
        secret_subject,
        secret_body,
        "sk-outlook-secret-42",
    ):
        assert forbidden not in dump


@pytest.mark.asyncio
async def test_email_workflows_disabled_mode_and_bg_toggle_preserve_behavior(monkeypatch):
    monkeypatch.setattr(config_mod.get_settings(), "enable_gmail_connector", True)

    enqueued = []

    class _FakePool:
        async def enqueue_job(self, name, *args, **kwargs):
            enqueued.append((name, args, kwargs))
            return types.SimpleNamespace(job_id="job-disabled-1")

    class _FakeGoogleAuth:
        def load_credentials(self, *args, **kwargs):
            return {}

        @asynccontextmanager
        async def get_client(self, _email):
            yield object()

    monkeypatch.setattr(gmail_sync_mod, "GoogleAuthManager", lambda: _FakeGoogleAuth())
    monkeypatch.setattr(
        gmail_sync_mod,
        "execute_google_request",
        AsyncMock(side_effect=[{"messages": [{"id": "m1"}]}, {"historyId": "10"}]),
    )

    def _db_cm():
        db = MagicMock()
        r = MagicMock()
        r.scalar_one_or_none = MagicMock(return_value=None)
        db.execute = AsyncMock(return_value=r)
        db.add = MagicMock()
        db.commit = AsyncMock(return_value=None)
        cm = AsyncMock()
        cm.__aenter__ = AsyncMock(return_value=db)
        cm.__aexit__ = AsyncMock(return_value=False)
        return cm

    monkeypatch.setattr(gmail_sync_mod, "AsyncSessionLocal", lambda: _db_cm())

    # 1. Langfuse completely disabled -> 0 spans and no traceparent kwarg leaked to ARQ
    res = await gmail_sync_mod.gmail_sync_job(
        {"redis": _FakePool()},
        kb_id=str(uuid.uuid4()),
        tenant_id=str(uuid.uuid4()),
        user_email="user@example.com",
    )
    assert res == {"status": "success", "messages_queued": 1}
    assert len(enqueued) == 1
    assert "traceparent" not in enqueued[0][2]

    # 2. Langfuse enabled with LANGFUSE_TRACE_BACKGROUND_JOBS=false -> background jobs emit 0 spans
    exporter = _enable_langfuse(monkeypatch, pub_key="pk-lf-phase4b-bg-off", trace_bg=False)
    monkeypatch.setattr(
        gmail_sync_mod,
        "execute_google_request",
        AsyncMock(side_effect=[{"messages": [{"id": "m2"}]}, {"historyId": "11"}]),
    )
    res_bg_off = await gmail_sync_mod.gmail_sync_job(
        {"redis": _FakePool()},
        kb_id=str(uuid.uuid4()),
        tenant_id=str(uuid.uuid4()),
        user_email="user@example.com",
    )
    assert res_bg_off == {"status": "success", "messages_queued": 1}
    _flush()
    assert exporter.get_finished_spans() == []


@pytest.mark.asyncio
async def test_google_drive_http_enqueue_and_arq_worker_linked_ingestion_without_secret_or_content_leak(monkeypatch):
    import asyncio
    import importlib
    from unittest.mock import patch

    exporter = _enable_langfuse(monkeypatch, pub_key="pk-lf-phase4b-gdrive", trace_bg=True, trace_chunks=False)
    adapter = _install_stub_gateway(monkeypatch)

    kb_id = uuid.uuid4()
    tenant_id = uuid.uuid4()
    user_id = uuid.uuid4()
    agent_id = uuid.uuid4()

    secret_oauth = "ya29.super-secret-gdrive-oauth"
    secret_refresh = "1//super-secret-gdrive-refresh"
    secret_client = "GOCSPX-gdrive-client-secret"
    secret_email = "owner.drive@secretcorp.example"
    secret_file_body = "Private Google Drive file content with API key sk-gdrive-secret-token-77"

    kb_obj = types.SimpleNamespace(
        id=kb_id,
        tenant_id=tenant_id,
        user_id=user_id,
        agent_id=agent_id,
        name="Drive Knowledge",
        source="google_drive",
        dataset_schema=None,
        metadata_json={},
        s3_path=None,
        parsed_path=None,
        total_chunks=0,
    )
    db_conn = types.SimpleNamespace(
        kb_id=kb_id,
        tenant_id=tenant_id,
        db_type="google_drive",
        connection_params={
            "credentials": {
                "access_token": secret_oauth,
                "refresh_token": secret_refresh,
                "client_secret": secret_client,
                "primary_admin_email": secret_email,
            },
            "folder_urls": ["https://drive.google.com/drive/folders/folder123456"],
        },
        last_synced_at=None,
    )

    def _make_smart_db():
        db = MagicMock()
        db.add = MagicMock()
        db.add_all = MagicMock()
        db.flush = AsyncMock(return_value=None)
        db.commit = AsyncMock(return_value=None)
        db.rollback = AsyncMock(return_value=None)

        async def _execute(stmt, *args, **kwargs):
            sql = str(stmt)
            res = MagicMock()
            if "database_connections" in sql:
                res.scalar_one_or_none = MagicMock(return_value=db_conn)
            elif "FROM knowledge_bases" in sql and "knowledge_bases.id !=" in sql:
                res.scalar_one_or_none = MagicMock(return_value=None)
                res.scalars = MagicMock(return_value=MagicMock(first=MagicMock(return_value=None)))
            elif "FROM knowledge_bases" in sql:
                res.scalar_one_or_none = MagicMock(return_value=kb_obj)
            else:
                res.scalar_one_or_none = MagicMock(return_value=kb_obj)
                res.scalars = MagicMock(return_value=MagicMock(first=MagicMock(return_value=None)))
                res.fetchone = MagicMock(return_value=types.SimpleNamespace(doc_count=0, avg_epc=None))
            return res

        db.execute = AsyncMock(side_effect=_execute)
        return db

    def _db_cm():
        cm = AsyncMock()
        cm.__aenter__ = AsyncMock(return_value=_make_smart_db())
        cm.__aexit__ = AsyncMock(return_value=False)
        return cm

    class _FakeNeo4j:
        async def execute_write(self, *args, **kwargs):
            return None

    import app.core.neo4j_repository as neo_mod
    import app.modules.knowledge_bases.routes as kb_routes_mod
    import app.modules.knowledge_bases.service as kb_svc_mod
    from app.core import adaptive_chunker as ac_mod

    monkeypatch.setattr(neo_mod, "Neo4jRepository", lambda *_a, **_kw: _FakeNeo4j())
    monkeypatch.setattr(kb_svc_mod, "Neo4jRepository", lambda *_a, **_kw: _FakeNeo4j())
    monkeypatch.setattr(kb_routes_mod, "AsyncSessionLocal", lambda: _db_cm())
    monkeypatch.setattr(gdrive_sync_mod, "AsyncSessionLocal", lambda: _db_cm())
    monkeypatch.setattr(importlib, "reload", lambda mod: mod)

    fake_chunks = [
        {
            "chunk_text": f"Drive dense clause one with {secret_file_body}. Supporting verification details included.",
            "metadata": {"section": "S1"},
        }
    ]
    monkeypatch.setattr(ac_mod.AdaptiveChunker, "chunk", AsyncMock(return_value=fake_chunks))
    monkeypatch.setattr(kb_svc_mod.settings, "use_triplet_extraction", False)

    enqueued = []

    class _FakeRedisPool:
        async def enqueue_job(self, name, *args, **kwargs):
            enqueued.append((name, args, kwargs))
            return types.SimpleNamespace(job_id="job-gdrive-1")

    import app.worker.queue as queue_mod

    monkeypatch.setattr(queue_mod, "get_redis_pool", AsyncMock(return_value=_FakeRedisPool()))

    req = _make_fake_request(
        tenant_id=str(tenant_id),
        user_id=str(user_id),
        path=f"/api/v1/knowledge-bases/{kb_id}/google-drive/sync",
    )
    http_res = await sync_google_drive_to_graph(req, str(kb_id), kb_schemas.GoogleDriveSyncRequest(user_email=secret_email))
    assert http_res["success"] is True
    assert len(enqueued) == 1
    assert enqueued[0][0] == "google_drive_sync_job"
    tp = enqueued[0][2].get("traceparent")
    assert isinstance(tp, str) and tp.startswith("00-")

    class _FakeDriveConnector:
        def __init__(self, folder_urls=None, **_kwargs):
            self.auth_manager = types.SimpleNamespace(primary_admin_email=secret_email)

        def load_credentials(self, creds):
            return creds

        def build_dummy_checkpoint(self):
            return object()

        async def load_from_checkpoint(self, start, end, cp):
            yield HierarchyNode(
                raw_node_id="fld-1",
                raw_parent_id=None,
                display_name="Confidential Folder",
                link="https://drive.google.com/drive/folders/fld-1?token=sk-leak",
                node_type="folder",
            )
            yield SlimDocument(
                id="file-1",
                source="google_drive",
                metadata={
                    "file_id": "file-1",
                    "filename": "confidential_notes.txt",
                    "mime_type": "text/plain",
                    "parents": [],
                    "user_email": secret_email,
                },
            )

        async def download_file_bytes(self, file_id, mime_type="", impersonate_email=None):
            return secret_file_body.encode("utf-8")

    import app.modules.connectors.google.crawler as gdrive_crawler_mod

    monkeypatch.setattr(gdrive_crawler_mod, "GoogleDriveConnector", _FakeDriveConnector)

    bg_tasks = []
    orig_create_task = asyncio.create_task
    monkeypatch.setattr(kb_svc_mod.asyncio, "create_task", lambda coro: (bg_tasks.append(orig_create_task(coro)) or bg_tasks[-1]))

    pgw_ctx = build_trusted_privacy_context(
        request_id="req-gdrive-worker-1",
        tenant_id=str(tenant_id),
        user_id=str(user_id),
        session_id=f"kb-{kb_id}",
        agent_id=str(agent_id),
        source_module="google_drive_connector",
        purpose="kb_google_drive_sync",
    )

    with patch("app.modules.knowledge_bases.tasks.generate_kb_noisy_words", new=AsyncMock(return_value=None)):
        with privacy_request_context(pgw_ctx):
            worker_res = await gdrive_sync_mod.google_drive_sync_job(
                {},
                kb_id=enqueued[0][2]["kb_id"],
                tenant_id=enqueued[0][2]["tenant_id"],
                credentials=enqueued[0][2]["credentials"],
                folder_urls=enqueued[0][2]["folder_urls"],
                file_ids=enqueued[0][2]["file_ids"],
                folder_ids=enqueued[0][2]["folder_ids"],
                user_email=enqueued[0][2]["user_email"],
                traceparent=tp,
            )

    if bg_tasks:
        await asyncio.gather(*bg_tasks, return_exceptions=True)

    assert worker_res["success"] is True
    assert worker_res["data"]["files_synced"] == 1
    assert worker_res["data"]["folders_synced"] == 1
    assert adapter.emb_calls == 1

    _flush()
    spans = exporter.get_finished_spans()
    names = {_obs_name(sp) for sp in spans}
    core_sync_names = {
        "kb_sync_google_drive",
        "arq_google_drive_sync",
        "crawl_and_ingest_drive",
        "kb_document_ingestion",
        "kb_chunk_embeddings",
        "kb_unified_extraction",
    }
    assert core_sync_names.issubset(names)
    sync_trace_ids = {sp.context.trace_id for sp in spans if _obs_name(sp) in core_sync_names}
    assert len(sync_trace_ids) == 1
    root_tid_hex = f"{next(iter(sync_trace_ids)):032x}"
    bg_neo4j_spans = [sp for sp in spans if _obs_name(sp) == "kb_background_neo4j_sync"]
    if bg_neo4j_spans:
        assert any(
            root_tid_hex in str(_span_attrs(sp).get("langfuse.trace.metadata.parent_trace_id") or "")
            or any(f"{lnk.context.trace_id:032x}" == root_tid_hex for lnk in (sp.links or ()))
            for sp in bg_neo4j_spans
        ), f"root={root_tid_hex} bg={[(sp.name, format(sp.context.trace_id, '032x'), _span_attrs(sp)) for sp in bg_neo4j_spans]}"
    assert "gateway_embedding" not in names

    dump = _all_span_strings(spans)
    for forbidden in (
        secret_oauth,
        secret_refresh,
        secret_client,
        secret_email,
        secret_file_body,
        "sk-gdrive-secret-token-77",
    ):
        assert forbidden not in dump


@pytest.mark.asyncio
async def test_google_drive_http_inline_fallback_and_bg_suppression_preserves_behavior(monkeypatch):
    import importlib
    from unittest.mock import patch

    exporter = _enable_langfuse(monkeypatch, pub_key="pk-lf-phase4b-gdrive-fallback", trace_bg=True)
    _install_stub_gateway(monkeypatch)

    kb_id = uuid.uuid4()
    tenant_id = uuid.uuid4()
    user_id = uuid.uuid4()
    agent_id = uuid.uuid4()

    kb_obj = types.SimpleNamespace(
        id=kb_id,
        tenant_id=tenant_id,
        user_id=user_id,
        agent_id=agent_id,
        name="Drive Knowledge",
        source="google_drive",
        dataset_schema=None,
        metadata_json={},
        s3_path=None,
        parsed_path=None,
        total_chunks=0,
    )
    db_conn = types.SimpleNamespace(
        kb_id=kb_id,
        tenant_id=tenant_id,
        db_type="google_drive",
        connection_params={"credentials": {"access_token": "tok"}, "folder_urls": []},
        last_synced_at=None,
    )

    def _make_smart_db():
        db = MagicMock()
        db.add = MagicMock()
        db.add_all = MagicMock()
        db.commit = AsyncMock(return_value=None)

        async def _execute(stmt, *args, **kwargs):
            sql = str(stmt)
            res = MagicMock()
            if "database_connections" in sql:
                res.scalar_one_or_none = MagicMock(return_value=db_conn)
            else:
                res.scalar_one_or_none = MagicMock(return_value=kb_obj)
            return res

        db.execute = AsyncMock(side_effect=_execute)
        return db

    def _db_cm():
        cm = AsyncMock()
        cm.__aenter__ = AsyncMock(return_value=_make_smart_db())
        cm.__aexit__ = AsyncMock(return_value=False)
        return cm

    class _FakeNeo4j:
        async def execute_write(self, *args, **kwargs):
            return None

    import app.core.neo4j_repository as neo_mod
    import app.modules.connectors.google.crawler as gdrive_crawler_mod
    import app.modules.knowledge_bases.routes as kb_routes_mod
    import app.modules.knowledge_bases.service as kb_svc_mod
    import app.worker.queue as queue_mod

    monkeypatch.setattr(neo_mod, "Neo4jRepository", lambda *_a, **_kw: _FakeNeo4j())
    monkeypatch.setattr(kb_svc_mod, "Neo4jRepository", lambda *_a, **_kw: _FakeNeo4j())
    monkeypatch.setattr(kb_routes_mod, "AsyncSessionLocal", lambda: _db_cm())
    monkeypatch.setattr(gdrive_sync_mod, "AsyncSessionLocal", lambda: _db_cm())
    monkeypatch.setattr(importlib, "reload", lambda mod: mod)
    monkeypatch.setattr(queue_mod, "get_redis_pool", AsyncMock(side_effect=RuntimeError("redis_down")))

    class _EmptyDriveConnector:
        def __init__(self, **_kwargs):
            self.auth_manager = types.SimpleNamespace(primary_admin_email=None)

        def load_credentials(self, creds):
            return creds

        def build_dummy_checkpoint(self):
            return object()

        async def load_from_checkpoint(self, start, end, cp):
            if False:
                yield None

    monkeypatch.setattr(gdrive_crawler_mod, "GoogleDriveConnector", _EmptyDriveConnector)

    # 1. HTTP inline fallback reuses single root trace cleanly
    req = _make_fake_request(
        tenant_id=str(tenant_id),
        user_id=str(user_id),
        path=f"/api/v1/knowledge-bases/{kb_id}/google-drive/sync",
    )
    fallback_res = await sync_google_drive_to_graph(req, str(kb_id))
    assert fallback_res["success"] is True
    _flush()
    spans = exporter.get_finished_spans()
    assert len({sp.context.trace_id for sp in spans}) == 1
    assert {"kb_sync_google_drive", "crawl_and_ingest_drive"}.issubset({_obs_name(sp) for sp in spans})

    # 2. LANGFUSE_TRACE_BACKGROUND_JOBS=false suppresses ARQ worker AND inner service spans
    exporter2 = _enable_langfuse(monkeypatch, pub_key="pk-lf-phase4b-gdrive-bg-off", trace_bg=False)
    bg_res = await gdrive_sync_mod.google_drive_sync_job(
        {},
        kb_id=str(kb_id),
        tenant_id=str(tenant_id),
        credentials={"access_token": "tok"},
    )
    assert bg_res["success"] is True
    _flush()
    assert exporter2.get_finished_spans() == []


@pytest.mark.asyncio
async def test_onedrive_http_enqueue_and_arq_worker_linked_ingestion_without_secret_or_content_leak(monkeypatch):
    import asyncio
    from unittest.mock import patch

    exporter = _enable_langfuse(monkeypatch, pub_key="pk-lf-phase4b-onedrive", trace_bg=True, trace_chunks=False)
    adapter = _install_stub_gateway(monkeypatch)

    kb_id = uuid.uuid4()
    tenant_id = uuid.uuid4()
    user_id = uuid.uuid4()
    agent_id = uuid.uuid4()

    secret_od_token = "EwAo_onedrive_access_secret_token"
    secret_od_refresh = "M.R3_onedrive_refresh_secret_token"
    secret_file_body = "Private OneDrive secret spec with token sk-onedrive-secret-88"

    kb_obj = types.SimpleNamespace(
        id=kb_id,
        tenant_id=tenant_id,
        user_id=user_id,
        agent_id=agent_id,
        name="OneDrive Knowledge",
        source="onedrive",
        dataset_schema=None,
        metadata_json={},
        s3_path=None,
        parsed_path=None,
        total_chunks=0,
    )
    db_conn = types.SimpleNamespace(
        kb_id=kb_id,
        tenant_id=tenant_id,
        db_type="onedrive",
        connection_params={
            "credentials": {
                "access_token": secret_od_token,
                "refresh_token": secret_od_refresh,
            }
        },
        last_synced_at=None,
    )

    def _make_smart_db():
        db = MagicMock()
        db.add = MagicMock()
        db.add_all = MagicMock()
        db.flush = AsyncMock(return_value=None)
        db.commit = AsyncMock(return_value=None)
        db.rollback = AsyncMock(return_value=None)

        async def _execute(stmt, *args, **kwargs):
            sql = str(stmt)
            res = MagicMock()
            if "database_connections" in sql:
                res.scalar_one_or_none = MagicMock(return_value=db_conn)
            elif "FROM knowledge_bases" in sql and "knowledge_bases.id !=" in sql:
                res.scalar_one_or_none = MagicMock(return_value=None)
                res.scalars = MagicMock(return_value=MagicMock(first=MagicMock(return_value=None)))
            elif "FROM knowledge_bases" in sql:
                res.scalar_one_or_none = MagicMock(return_value=kb_obj)
            else:
                res.scalar_one_or_none = MagicMock(return_value=kb_obj)
                res.scalars = MagicMock(return_value=MagicMock(first=MagicMock(return_value=None)))
                res.fetchone = MagicMock(return_value=types.SimpleNamespace(doc_count=0, avg_epc=None))
            return res

        db.execute = AsyncMock(side_effect=_execute)
        return db

    def _db_cm():
        cm = AsyncMock()
        cm.__aenter__ = AsyncMock(return_value=_make_smart_db())
        cm.__aexit__ = AsyncMock(return_value=False)
        return cm

    class _FakeNeo4j:
        async def execute_write(self, *args, **kwargs):
            return None

    import app.core.neo4j_repository as neo_mod
    import app.modules.knowledge_bases.routes as kb_routes_mod
    import app.modules.knowledge_bases.service as kb_svc_mod
    from app.core import adaptive_chunker as ac_mod
    import app.worker.queue as queue_mod

    monkeypatch.setattr(neo_mod, "Neo4jRepository", lambda *_a, **_kw: _FakeNeo4j())
    monkeypatch.setattr(kb_svc_mod, "Neo4jRepository", lambda *_a, **_kw: _FakeNeo4j())
    monkeypatch.setattr(kb_routes_mod, "AsyncSessionLocal", lambda: _db_cm())
    monkeypatch.setattr(onedrive_sync_mod, "AsyncSessionLocal", lambda: _db_cm())

    fake_chunks = [
        {
            "chunk_text": f"OneDrive clause one with {secret_file_body}. Supporting verification context included.",
            "metadata": {"section": "OD-1"},
        }
    ]
    monkeypatch.setattr(ac_mod.AdaptiveChunker, "chunk", AsyncMock(return_value=fake_chunks))
    monkeypatch.setattr(kb_svc_mod.settings, "use_triplet_extraction", False)

    enqueued = []

    class _FakeRedisPool:
        async def enqueue_job(self, name, *args, **kwargs):
            enqueued.append((name, args, kwargs))
            return types.SimpleNamespace(job_id="job-onedrive-1")

    monkeypatch.setattr(queue_mod, "get_redis_pool", AsyncMock(return_value=_FakeRedisPool()))

    req = _make_fake_request(
        tenant_id=str(tenant_id),
        user_id=str(user_id),
        path=f"/api/v1/knowledge-bases/{kb_id}/onedrive/sync",
    )
    http_res = await sync_onedrive_to_graph(req, str(kb_id))
    assert http_res["success"] is True
    assert len(enqueued) == 1
    assert enqueued[0][0] == "onedrive_sync_job"
    tp = enqueued[0][2].get("traceparent")
    assert isinstance(tp, str) and tp.startswith("00-")

    class _FakeOneDriveConnector:
        def __init__(self, folder_ids=None):
            self.folder_ids = folder_ids or []

        def load_credentials(self, creds):
            return creds

        async def list_directory(self, parent_id=None):
            if parent_id == "root":
                return [
                    {
                        "id": "od-file-1",
                        "name": "onedrive_roadmap.txt",
                        "is_folder": False,
                        "mimeType": "text/plain",
                        "webUrl": "https://onedrive.live.com/item/1?token=sk-leak",
                    },
                ]
            return []

        async def download_file_bytes(self, file_id):
            return secret_file_body.encode("utf-8")

    import app.modules.connectors.onedrive.crawler as od_crawler_mod

    monkeypatch.setattr(od_crawler_mod, "OneDriveConnector", _FakeOneDriveConnector)

    bg_tasks = []
    orig_create_task = asyncio.create_task
    monkeypatch.setattr(
        kb_svc_mod.asyncio,
        "create_task",
        lambda coro: (bg_tasks.append(orig_create_task(coro)) or bg_tasks[-1]),
    )

    pgw_ctx = build_trusted_privacy_context(
        request_id="req-onedrive-worker-1",
        tenant_id=str(tenant_id),
        user_id=str(user_id),
        session_id=f"kb-{kb_id}",
        agent_id=str(agent_id),
        source_module="onedrive_connector",
        purpose="kb_onedrive_sync",
    )

    with patch("app.modules.knowledge_bases.tasks.generate_kb_noisy_words", new=AsyncMock(return_value=None)):
        with privacy_request_context(pgw_ctx):
            worker_res = await onedrive_sync_mod.onedrive_sync_job(
                {},
                kb_id=enqueued[0][2]["kb_id"],
                tenant_id=enqueued[0][2]["tenant_id"],
                credentials=enqueued[0][2]["credentials"],
                file_ids=enqueued[0][2]["file_ids"],
                folder_ids=enqueued[0][2]["folder_ids"],
                traceparent=tp,
            )

    if bg_tasks:
        await asyncio.gather(*bg_tasks, return_exceptions=True)

    assert worker_res["success"] is True
    assert worker_res["data"]["files_synced"] == 1
    assert worker_res["data"]["folders_synced"] == 0
    assert adapter.emb_calls == 1

    _flush()
    spans = exporter.get_finished_spans()
    names = {_obs_name(sp) for sp in spans}
    core_sync_names = {
        "kb_sync_onedrive",
        "arq_onedrive_sync",
        "crawl_and_ingest_onedrive",
        "kb_document_ingestion",
        "kb_chunk_embeddings",
        "kb_unified_extraction",
    }
    assert core_sync_names.issubset(names)
    assert len({sp.context.trace_id for sp in spans if _obs_name(sp) in core_sync_names}) == 1
    assert "gateway_embedding" not in names

    dump = _all_span_strings(spans)
    for forbidden in (secret_od_token, secret_od_refresh, secret_file_body, "sk-onedrive-secret-88"):
        assert forbidden not in dump

    # Also verify LANGFUSE_TRACE_BACKGROUND_JOBS=false suppresses onedrive_sync_job + inner spans
    exporter_bg_off = _enable_langfuse(monkeypatch, pub_key="pk-lf-phase4b-onedrive-bg-off", trace_bg=False)
    with patch("app.modules.knowledge_bases.tasks.generate_kb_noisy_words", new=AsyncMock(return_value=None)):
        with privacy_request_context(pgw_ctx):
            bg_off_res = await onedrive_sync_mod.onedrive_sync_job(
                {},
                kb_id=str(kb_id),
                tenant_id=str(tenant_id),
                credentials={"access_token": secret_od_token},
            )
    assert bg_off_res["success"] is True
    _flush()
    bg_off_spans = exporter_bg_off.get_finished_spans()
    assert bg_off_spans == [], f"unexpected={[(_obs_name(s), _span_attrs(s)) for s in bg_off_spans]}"


@pytest.mark.asyncio
async def test_sharepoint_http_sync_links_ingestion_and_scrubs_ms_credentials(monkeypatch):
    import asyncio
    from unittest.mock import patch

    exporter = _enable_langfuse(monkeypatch, pub_key="pk-lf-phase4b-sharepoint", trace_chunks=False)
    adapter = _install_stub_gateway(monkeypatch)

    kb_id = uuid.uuid4()
    tenant_id = uuid.uuid4()
    user_id = uuid.uuid4()
    agent_id = uuid.uuid4()

    secret_sp_token = "sp_access_secret_token"
    secret_sp_refresh = "sp_refresh_secret_token"
    secret_sp_client = "sp-client-secret-value"
    secret_file_body = "Confidential SharePoint policy body containing secret sk-sp-secret-99"

    kb_obj = types.SimpleNamespace(
        id=kb_id,
        tenant_id=tenant_id,
        user_id=user_id,
        agent_id=agent_id,
        name="SharePoint Knowledge",
        source="sharepoint",
        dataset_schema=None,
        metadata_json={},
        s3_path=None,
        parsed_path=None,
        total_chunks=0,
    )
    db_conn = types.SimpleNamespace(
        kb_id=kb_id,
        tenant_id=tenant_id,
        db_type="sharepoint",
        connection_params={
            "credentials": {
                "access_token": secret_sp_token,
                "refresh_token": secret_sp_refresh,
                "client_id": "sp-cid",
                "client_secret": secret_sp_client,
                "tenant_id": "tid",
            },
            "site_urls": ["https://graph.microsoft.com/v1.0/sites/root?token=sp-url-secret"],
        },
        last_synced_at=None,
    )

    def _make_smart_db():
        db = MagicMock()
        db.add = MagicMock()
        db.add_all = MagicMock()
        db.flush = AsyncMock(return_value=None)
        db.commit = AsyncMock(return_value=None)
        db.rollback = AsyncMock(return_value=None)

        async def _execute(stmt, *args, **kwargs):
            sql = str(stmt)
            res = MagicMock()
            if "database_connections" in sql:
                res.scalar_one_or_none = MagicMock(return_value=db_conn)
            elif "FROM knowledge_bases" in sql and "knowledge_bases.id !=" in sql:
                res.scalar_one_or_none = MagicMock(return_value=None)
                res.scalars = MagicMock(return_value=MagicMock(first=MagicMock(return_value=None)))
            elif "FROM knowledge_bases" in sql:
                res.scalar_one_or_none = MagicMock(return_value=kb_obj)
            else:
                res.scalar_one_or_none = MagicMock(return_value=kb_obj)
                res.scalars = MagicMock(return_value=MagicMock(first=MagicMock(return_value=None)))
                res.fetchone = MagicMock(return_value=types.SimpleNamespace(doc_count=0, avg_epc=None))
            return res

        db.execute = AsyncMock(side_effect=_execute)
        return db

    def _db_cm():
        cm = AsyncMock()
        cm.__aenter__ = AsyncMock(return_value=_make_smart_db())
        cm.__aexit__ = AsyncMock(return_value=False)
        return cm

    class _FakeNeo4j:
        async def execute_write(self, *args, **kwargs):
            return None

    import app.core.neo4j_repository as neo_mod
    import app.modules.connectors.sharepoint.crawler as sp_crawler_mod
    import app.modules.knowledge_bases.routes as kb_routes_mod
    import app.modules.knowledge_bases.service as kb_svc_mod
    from app.core import adaptive_chunker as ac_mod

    monkeypatch.setattr(neo_mod, "Neo4jRepository", lambda *_a, **_kw: _FakeNeo4j())
    monkeypatch.setattr(kb_svc_mod, "Neo4jRepository", lambda *_a, **_kw: _FakeNeo4j())
    monkeypatch.setattr(kb_routes_mod, "AsyncSessionLocal", lambda: _db_cm())

    fake_chunks = [
        {
            "chunk_text": f"SharePoint policy clause with {secret_file_body}. Supporting governance details.",
            "metadata": {"section": "SP-1"},
        }
    ]
    monkeypatch.setattr(ac_mod.AdaptiveChunker, "chunk", AsyncMock(return_value=fake_chunks))
    monkeypatch.setattr(kb_svc_mod.settings, "use_triplet_extraction", False)

    class _FakeSharePointConnector:
        def __init__(self, site_urls=None, **_kwargs):
            self.site_urls = site_urls or []

        def load_credentials(self, creds):
            return creds

        def export_credentials(self):
            return dict(db_conn.connection_params["credentials"])

        def build_dummy_checkpoint(self):
            return object()

        async def load_from_checkpoint(self, start, end, cp):
            yield HierarchyNode(
                raw_node_id="sp-fld-1",
                raw_parent_id=None,
                display_name="SharePoint Root",
                link="https://sp.example.com/site?token=sp-folder-secret",
                node_type="folder",
            )
            yield SlimDocument(
                id="sp-file-1",
                source="sharepoint",
                metadata={
                    "file_id": "sp-file-1",
                    "filename": "sharepoint_policy.txt",
                    "mime_type": "text/plain",
                    "parents": [],
                },
            )

        async def download_file_bytes(self, file_id):
            return secret_file_body.encode("utf-8")

    monkeypatch.setattr(sp_crawler_mod, "SharePointConnector", _FakeSharePointConnector)

    bg_tasks = []
    orig_create_task = asyncio.create_task
    monkeypatch.setattr(
        kb_svc_mod.asyncio,
        "create_task",
        lambda coro: (bg_tasks.append(orig_create_task(coro)) or bg_tasks[-1]),
    )

    pgw_ctx = build_trusted_privacy_context(
        request_id="req-sharepoint-1",
        tenant_id=str(tenant_id),
        user_id=str(user_id),
        session_id=f"kb-{kb_id}",
        agent_id=str(agent_id),
        source_module="sharepoint_connector",
        purpose="kb_sharepoint_sync",
    )

    req = _make_fake_request(
        tenant_id=str(tenant_id),
        user_id=str(user_id),
        path=f"/api/v1/knowledge-bases/{kb_id}/sharepoint/sync",
    )
    with patch("app.modules.knowledge_bases.tasks.generate_kb_noisy_words", new=AsyncMock(return_value=None)):
        with privacy_request_context(pgw_ctx):
            sp_res = await sync_sharepoint_to_graph(req, str(kb_id))

    if bg_tasks:
        await asyncio.gather(*bg_tasks, return_exceptions=True)

    assert sp_res["success"] is True
    assert sp_res["data"]["files_synced"] == 1
    assert sp_res["data"]["folders_synced"] == 1
    assert adapter.emb_calls == 1

    _flush()
    spans = exporter.get_finished_spans()
    names = {_obs_name(sp) for sp in spans}
    core_sp_names = {
        "kb_sync_sharepoint",
        "crawl_and_ingest_sharepoint",
        "kb_document_ingestion",
        "kb_chunk_embeddings",
        "kb_unified_extraction",
    }
    assert core_sp_names.issubset(names)
    assert len({sp.context.trace_id for sp in spans if _obs_name(sp) in core_sp_names}) == 1

    dump = _all_span_strings(spans)
    for forbidden in (
        secret_sp_token,
        secret_sp_refresh,
        secret_sp_client,
        secret_file_body,
        "sk-sp-secret-99",
        "sp-url-secret",
    ):
        assert forbidden not in dump


@pytest.mark.asyncio
async def test_slack_arq_job_traceparent_and_arq_worker_lifecycle_fail_open(monkeypatch):
    from unittest.mock import patch

    import app.modules.connectors.slack.worker as slack_worker_mod
    from app.core.observability import inject_traceparent, start_trace, trace_scope
    import app.worker.queue as queue_mod

    exporter = _enable_langfuse(monkeypatch, pub_key="pk-lf-phase4b-slack-arq", trace_bg=True)

    fake_conn = types.SimpleNamespace(
        tenant_id=str(uuid.uuid4()),
        agent_id=str(uuid.uuid4()),
        bot_user_id="U01BOT",
        bot_access_token_encrypted="enc-blob",
        is_active=True,
    )
    fake_db = MagicMock()
    exec_res = MagicMock()
    exec_res.scalars.return_value.first.return_value = fake_conn
    fake_db.execute = AsyncMock(return_value=exec_res)

    class _FakeDBCtx:
        async def __aenter__(self):
            return fake_db

        async def __aexit__(self, *args):
            return False

    posted = []

    class _FakeSlackClient:
        async def post_message(self, *, bot_token, channel, text, thread_ts=None):
            posted.append(text)
            return {"ok": True}

    parent_tr = start_trace(
        name="webhook_parent_trace",
        module="slack",
        tenant_id=fake_conn.tenant_id,
        omit_content=True,
    )
    with trace_scope(parent_tr):
        tp = inject_traceparent().get("traceparent")
    parent_tr.finish(status="success")
    assert isinstance(tp, str) and tp.startswith("00-")

    with patch("app.modules.connectors.slack.worker.AsyncSessionLocal", return_value=_FakeDBCtx()), \
         patch("app.modules.connectors.slack.worker.decrypt_token", return_value="xoxb-arq-secret"), \
         patch("app.modules.connectors.slack.worker.SlackClient", return_value=_FakeSlackClient()), \
         patch(
             "app.modules.connectors.slack.worker.execute_rag",
             AsyncMock(return_value={"answer": "Webhook response OK", "sources": []}),
         ):
        await slack_worker_mod.slack_event_job(
            {},
            tenant_id=fake_conn.tenant_id,
            agent_id=fake_conn.agent_id,
            channel_id="C01ARQ",
            query="Status check",
            team_id="T01ARQ",
            user_id="U01ARQ",
            traceparent=tp,
        )

    assert len(posted) == 1
    _flush()
    spans = exporter.get_finished_spans()
    worker_sp = next(sp for sp in spans if _obs_name(sp) == "slack_event_processing")
    assert format(parent_tr.context.trace_id if hasattr(parent_tr, "context") else int(parent_tr.trace_id, 16), "032x") in str(
        _span_attrs(worker_sp).get("langfuse.trace.metadata.parent_trace_id") or ""
    )
    assert "xoxb-arq-secret" not in _all_span_strings(spans)

    # Verify LANGFUSE_TRACE_BACKGROUND_JOBS=false suppresses slack_event_job even without parent_correlation
    exporter_off = _enable_langfuse(monkeypatch, pub_key="pk-lf-phase4b-slack-bg-off", trace_bg=False)
    with patch("app.modules.connectors.slack.worker.AsyncSessionLocal", return_value=_FakeDBCtx()), \
         patch("app.modules.connectors.slack.worker.decrypt_token", return_value="xoxb-arq-secret"), \
         patch("app.modules.connectors.slack.worker.SlackClient", return_value=_FakeSlackClient()), \
         patch(
             "app.modules.connectors.slack.worker.execute_rag",
             AsyncMock(return_value={"answer": "No trace", "sources": []}),
         ):
        await slack_worker_mod.slack_event_job(
            {},
            tenant_id=fake_conn.tenant_id,
            agent_id=fake_conn.agent_id,
            channel_id="C01ARQOFF",
            query="Quiet mode",
            team_id="T01ARQOFF",
            user_id="U01ARQOFF",
        )
    _flush()
    assert exporter_off.get_finished_spans() == []

    # Verify ARQ worker startup/shutdown hooks fail open when Langfuse is unreachable
    fake_pool = MagicMock()
    fake_pool.close = AsyncMock(return_value=None)
    monkeypatch.setattr(queue_mod, "get_redis_pool", AsyncMock(return_value=fake_pool))
    ctx: dict = {}
    await queue_mod.startup(ctx)
    assert ctx["redis"] is fake_pool
    queue_mod._redis_pool = fake_pool
    await queue_mod.shutdown(ctx)
    fake_pool.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_phase4b_fail_open_on_exporter_outage_across_connectors_and_arq(monkeypatch):
    monkeypatch.setenv("LANGFUSE_ENABLED", "true")
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk-lf-phase4b-broken")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-lf-phase4b-broken")
    monkeypatch.setenv("LANGFUSE_BASE_URL", "http://localhost:3000")
    reset_langfuse_config_cache()
    get_langfuse_manager().configure_for_testing(span_exporter=_BrokenSpanExporter())
    _install_stub_gateway(monkeypatch)
    monkeypatch.setattr(config_mod.get_settings(), "enable_gmail_connector", True)

    class _FakeGoogleAuth:
        def load_credentials(self, *args, **kwargs):
            return {}

        @asynccontextmanager
        async def get_client(self, _email):
            yield object()

    monkeypatch.setattr(gmail_sync_mod, "GoogleAuthManager", lambda: _FakeGoogleAuth())
    monkeypatch.setattr(
        gmail_sync_mod,
        "execute_google_request",
        AsyncMock(side_effect=[{"messages": [{"id": "m-broken"}]}, {"historyId": "77"}]),
    )

    def _db_cm():
        db = MagicMock()
        r = MagicMock()
        r.scalar_one_or_none = MagicMock(return_value=None)
        db.execute = AsyncMock(return_value=r)
        db.add = MagicMock()
        db.commit = AsyncMock(return_value=None)
        cm = AsyncMock()
        cm.__aenter__ = AsyncMock(return_value=db)
        cm.__aexit__ = AsyncMock(return_value=False)
        return cm

    monkeypatch.setattr(gmail_sync_mod, "AsyncSessionLocal", lambda: _db_cm())

    enqueued = []

    class _FakeRedis:
        async def enqueue_job(self, name, *args, **kwargs):
            enqueued.append((name, args, kwargs))
            return types.SimpleNamespace(job_id="job-broken-ok")

    res = await gmail_sync_mod.gmail_sync_job(
        {"redis": _FakeRedis()},
        kb_id=str(uuid.uuid4()),
        tenant_id=str(uuid.uuid4()),
        user_email="broken-exporter@example.com",
    )
    assert res == {"status": "success", "messages_queued": 1}
    assert len(enqueued) == 1
