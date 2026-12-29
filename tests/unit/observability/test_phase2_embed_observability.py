"""Focused tests for Phase 2 Module 2E: Embed HTTP & WebSocket observability behind LANGFUSE_TRACE_EMBED."""

from __future__ import annotations

import asyncio
import hashlib
import json
import types
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi import BackgroundTasks, UploadFile, WebSocketDisconnect
from opentelemetry.sdk.trace.export import SpanExporter, SpanExportResult
import pytest

from app.core.llm.gateway import (
    AIOperationType,
    AdapterTextResult,
    ChatMessage,
    ProviderAdapter,
    ProviderRegistry,
    ProviderResponseMetadata,
    ProviderTargetConfig,
    TextGenerationRequest,
    UniversalAIGatewayClient,
    UsageMetadata,
)
from app.core.observability import (
    get_active_trace,
    get_langfuse_manager,
    reset_langfuse_config_cache,
)
from app.modules.Embed.routes import (
    EmbedMessageRequest,
    _anonymize_embed_visitor,
    send_widget_message,
    upload_embed_attachment,
)
from app.modules.instant_pdf.schemas import DocumentStatus, UploadPDFResponse
from app.modules.privacy_gateway import PrivacyGateway, PrivacyGatewayConfig
from app.modules.rag.adapters import ChannelAdapter
from app.modules.rag.websocket_core import run_unified_rag_websocket_loop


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


_ENV_KEYS = (
    "LANGFUSE_ENABLED",
    "LANGFUSE_PUBLIC_KEY",
    "LANGFUSE_SECRET_KEY",
    "LANGFUSE_BASE_URL",
    "LANGFUSE_ENVIRONMENT",
    "LANGFUSE_REDACT_CONTENT",
    "LANGFUSE_TRACE_EMBED",
    "LANGFUSE_TRACE_BACKGROUND_JOBS",
    "LANGFUSE_TRACE_UNPARENTED_GATEWAY",
    "LANGFUSE_SAMPLE_RATE",
)


@pytest.fixture(autouse=True)
def _clean_obs(monkeypatch):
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
    key: str,
    trace_embed: bool,
    redact_content: bool = True,
) -> _InMemorySpanExporter:
    monkeypatch.setenv("LANGFUSE_ENABLED", "true")
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", f"pk-lf-{key}")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", f"sk-lf-{key}")
    monkeypatch.setenv("LANGFUSE_BASE_URL", "http://localhost:3000")
    monkeypatch.setenv("LANGFUSE_ENVIRONMENT", "test")
    monkeypatch.setenv("LANGFUSE_REDACT_CONTENT", "true" if redact_content else "false")
    monkeypatch.setenv("LANGFUSE_TRACE_EMBED", "true" if trace_embed else "false")
    monkeypatch.setenv("LANGFUSE_TRACE_BACKGROUND_JOBS", "true")
    monkeypatch.setenv("LANGFUSE_TRACE_UNPARENTED_GATEWAY", "true")
    reset_langfuse_config_cache()
    exporter = _InMemorySpanExporter()
    get_langfuse_manager().configure_for_testing(span_exporter=exporter)
    return exporter


def _flush_spans(exporter: _InMemorySpanExporter):
    get_langfuse_manager().flush()
    return exporter.get_finished_spans()


def _obs_name(sp) -> str:
    attrs = getattr(sp, "attributes", None) or {}
    return str(attrs.get("langfuse.observation.name") or sp.name or "")


@pytest.mark.asyncio
async def test_embed_default_disabled_suppresses_http_ws_gateway_and_background_spans(monkeypatch):
    # LANGFUSE_ENABLED=true, but LANGFUSE_TRACE_EMBED=false (default!)
    exporter = _enable_langfuse(monkeypatch, key="embed-off", trace_embed=False, redact_content=True)

    tenant_id = str(uuid.uuid4())
    agent_id = str(uuid.uuid4())
    session_id = str(uuid.uuid4())
    kb_id = str(uuid.uuid4())
    chunk_id = str(uuid.uuid4())
    visitor_raw = "visitor-secret-raw-id-123"

    registry = ProviderRegistry()

    class _FakeGenAdapter(ProviderAdapter):
        supported_operations = frozenset(AIOperationType)
        requires_output_receipt = False

        def __init__(self) -> None:
            super().__init__("deepinfra")

        async def _generate_text(self, payload):
            return AdapterTextResult(
                content="Widget answer.",
                metadata=ProviderResponseMetadata(
                    provider_id="deepinfra",
                    model_id=payload.target.model_id,
                    requested_model_id=payload.target.model_id,
                    operation=AIOperationType.TEXT_GENERATION,
                    finish_reason="stop",
                    latency_ms=5.0,
                    attempts=1,
                    retry_count=0,
                ),
                usage=UsageMetadata(prompt_tokens=10, completion_tokens=5, total_tokens=15),
            )

    registry.register(_FakeGenAdapter())
    gw = UniversalAIGatewayClient(
        registry=registry,
        privacy_gateway=PrivacyGateway(PrivacyGatewayConfig(enable_presidio=False)),
    )

    fake_db = AsyncMock()
    fake_db.commit = AsyncMock()

    class _FakeDBCtx:
        async def __aenter__(self):
            return fake_db

        async def __aexit__(self, *args):
            return False

    fake_widget_user = types.SimpleNamespace(id=str(uuid.uuid4()))
    fake_session = types.SimpleNamespace(id=session_id, agent_id=agent_id, message_count=1)
    fake_msg = types.SimpleNamespace(id=str(uuid.uuid4()), position=1)
    fake_kb = types.SimpleNamespace(id=kb_id, agent_id=agent_id, name="FAQ.pdf")

    async def _fake_generate_answer(*, privacy_context=None, **kwargs):
        # Invoke real Gateway inside Embed noop trace -> Case 2a MUST suppress unparented Gateway trace!
        if privacy_context is not None:
            await gw.generate_text(
                TextGenerationRequest(
                    context=privacy_context,
                    target=ProviderTargetConfig(provider_id="deepinfra", model_id="Qwen/Qwen2.5-72B"),
                    messages=[ChatMessage(role="user", content="Widget pricing question")],
                )
            )
        return {
            "answer": "Widget answer.",
            "sources": [{"chunk_id": chunk_id, "source": "FAQ.pdf", "score": 0.9}],
            "context": {"kb_id": kb_id},
            "stats": {"total_chunks": 1, "total_tokens": 15},
        }

    bg_tasks = BackgroundTasks()
    body = EmbedMessageRequest(
        tenant_id=tenant_id,
        message="What is widget pricing?",
        session_id=session_id,
        visitor_id=visitor_raw,
    )

    with patch("app.modules.Embed.routes.AsyncSessionLocal", return_value=_FakeDBCtx()), \
         patch("app.modules.Embed.routes.verify_agent_belongs_to_tenant", AsyncMock(return_value=True)), \
         patch("app.modules.Embed.routes._assert_plugin_active_or_503", AsyncMock(return_value=None)), \
         patch("app.modules.Embed.routes.get_or_create_widget_user", AsyncMock(return_value=fake_widget_user)), \
         patch("app.modules.Embed.routes.WebsitePluginServiceManager.auto_register_from_embed_traffic", AsyncMock()), \
         patch("app.modules.Embed.routes.WebsitePluginServiceManager.begin_request", AsyncMock()), \
         patch("app.modules.Embed.routes.WebsitePluginServiceManager.end_request", AsyncMock()), \
         patch("app.modules.chats.service.ChatRepository.get_session_by_id", AsyncMock(return_value=fake_session)), \
         patch("app.modules.chats.service.ChatRepository.add_message", AsyncMock(return_value=fake_msg)), \
         patch("app.modules.chats.service._fetch_memory_guidance", AsyncMock(return_value="")), \
         patch("app.modules.chats.service.KnowledgeBaseRepository.list_by_agent", AsyncMock(return_value=([fake_kb], 1))), \
         patch("app.modules.database_knowledgebase.structured_records.hybrid_orchestrator.AgentSourceInventory.has_structured_sources", AsyncMock(return_value=False)), \
         patch("app.modules.chats.service.RAGService.generate_answer", side_effect=_fake_generate_answer), \
         patch("app.modules.chats.service._save_memory_turn_background", AsyncMock()), \
         patch("app.modules.chats.knowledge_service.TripletExtractor") as mock_ext_cls, \
         patch("app.modules.chats.knowledge_service.TripletGraphWriter"):
        mock_ext_cls.return_value.extract_from_chunk = AsyncMock(
            return_value=types.SimpleNamespace(chunk_id=chunk_id, triplets=[], kb_id=kb_id)
        )
        res = await send_widget_message(agent_id=agent_id, body=body, background_tasks=bg_tasks)
        for task in bg_tasks.tasks:
            await task()

    assert res["data"]["answer"] == "Widget answer."
    assert get_active_trace() is None

    # Also exercise upload_embed_attachment with LANGFUSE_TRACE_EMBED=false
    fake_orch = MagicMock()
    fake_orch.upload_and_process = AsyncMock(
        return_value=UploadPDFResponse(
            doc_id="ephem_1",
            session_id=session_id,
            agent_id=agent_id,
            filename="doc.pdf",
            status=DocumentStatus.QUEUED,
            page_count=1,
            file_size_bytes=100,
        )
    )
    fake_upload = MagicMock(spec=UploadFile)
    fake_upload.filename = "doc.pdf"
    with patch("app.modules.Embed.routes.AsyncSessionLocal", return_value=_FakeDBCtx()), \
         patch("app.modules.Embed.routes._validate_embed_attachment_access", AsyncMock(return_value=(None, f"embed_visitor:{visitor_raw}", "vtok-secret"))), \
         patch("app.modules.instant_pdf.orchestrator.get_instant_pdf_orchestrator", return_value=fake_orch):
        up_resp = await upload_embed_attachment(
            agent_id=agent_id,
            file=fake_upload,
            tenant_id=tenant_id,
            session_id=session_id,
            vtoken="vtok-secret",
        )
    assert up_resp.status_code == 202

    assert _flush_spans(exporter) == []


@pytest.mark.asyncio
async def test_embed_enabled_uses_salted_anonymous_ids_and_enforces_tenant_isolation(monkeypatch):
    exporter = _enable_langfuse(monkeypatch, key="embed-on-1", trace_embed=True, redact_content=True)

    tenant_a = str(uuid.uuid4())
    tenant_b = str(uuid.uuid4())
    shared_raw_visitor = "visitor-alice@example.com"
    assert _anonymize_embed_visitor(tenant_a, shared_raw_visitor) != _anonymize_embed_visitor(tenant_b, shared_raw_visitor)
    assert "alice" not in _anonymize_embed_visitor(tenant_a, shared_raw_visitor)

    agent_a = str(uuid.uuid4())
    session_a = str(uuid.uuid4())
    kb_a = str(uuid.uuid4())
    fake_db = AsyncMock()
    fake_db.commit = AsyncMock()

    class _FakeDBCtx:
        async def __aenter__(self):
            return fake_db

        async def __aexit__(self, *args):
            return False

    fake_widget_user = types.SimpleNamespace(id=str(uuid.uuid4()))
    fake_session = types.SimpleNamespace(id=session_a, agent_id=agent_a, message_count=1)
    fake_msg = types.SimpleNamespace(id=str(uuid.uuid4()), position=1)
    fake_kb = types.SimpleNamespace(id=kb_a, agent_id=agent_a, name="WidgetKB.pdf")

    body = EmbedMessageRequest(
        tenant_id=tenant_a,
        message="Contact alice@example.com for invoice #999",
        session_id=session_a,
        visitor_id=shared_raw_visitor,
        vtoken="raw-vtoken-should-never-appear",
    )

    with patch("app.modules.Embed.routes.AsyncSessionLocal", return_value=_FakeDBCtx()), \
         patch("app.modules.Embed.routes.verify_agent_belongs_to_tenant", AsyncMock(return_value=True)), \
         patch("app.modules.Embed.routes._assert_plugin_active_or_503", AsyncMock(return_value=None)), \
         patch("app.modules.Embed.routes.get_or_create_widget_user", AsyncMock(return_value=fake_widget_user)), \
         patch("app.modules.Embed.routes.WebsitePluginServiceManager.auto_register_from_embed_traffic", AsyncMock()), \
         patch("app.modules.Embed.routes.WebsitePluginServiceManager.begin_request", AsyncMock()), \
         patch("app.modules.Embed.routes.WebsitePluginServiceManager.end_request", AsyncMock()), \
         patch("app.modules.chats.service.ChatRepository.get_session_by_id", AsyncMock(return_value=fake_session)), \
         patch("app.modules.chats.service.ChatRepository.add_message", AsyncMock(return_value=fake_msg)), \
         patch("app.modules.chats.service._fetch_memory_guidance", AsyncMock(return_value="")), \
         patch("app.modules.chats.service.KnowledgeBaseRepository.list_by_agent", AsyncMock(return_value=([fake_kb], 1))), \
         patch("app.modules.database_knowledgebase.structured_records.hybrid_orchestrator.AgentSourceInventory.has_structured_sources", AsyncMock(return_value=False)), \
         patch("app.modules.chats.service.RAGService.generate_answer", AsyncMock(return_value={"answer": "Details sent to [EMAIL_1].", "sources": [], "context": {}})), \
         patch("app.modules.chats.service._save_memory_turn_background", AsyncMock()), \
         patch("app.modules.chats.service.MemoryConsolidator.consolidate_interaction", AsyncMock(return_value={"facts_extracted": 0, "success": True})), \
         patch("app.modules.chats.service.PersonalMemoryService.add_memory", AsyncMock(return_value={"count": 0, "status": "no_info"})):
        res = await send_widget_message(agent_id=agent_a, body=body, background_tasks=BackgroundTasks())
        pending = [t for t in asyncio.all_tasks() if t is not asyncio.current_task() and not t.done()]
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
    assert "Details sent" in res["data"]["answer"]

    # Also test WebSocket Embed turn with LANGFUSE_TRACE_EMBED=true
    class _EmbedWSAdapter(ChannelAdapter):
        channel = "embed"

        def __init__(self):
            self._done = False
            self.sent = []

        async def receive(self, websocket):
            if not self._done:
                self._done = True
                return {"query": "What is my secret support PIN 1234?", "session_id": session_a}
            raise WebSocketDisconnect(code=1000)

        async def send(self, websocket, event):
            self.sent.append(event)

        async def send_error(self, websocket, detail):
            self.sent.append(types.SimpleNamespace(type="error", error_detail=detail))

    fake_chat_repo = MagicMock()
    fake_chat_repo.add_message = AsyncMock(return_value=types.SimpleNamespace(id=str(uuid.uuid4()), position=1))
    fake_chat_repo.get_recent_messages = AsyncMock(return_value=[])
    fake_chat_svc = types.SimpleNamespace(chat_repo=fake_chat_repo, _format_memory_context=lambda history, current_query: "")
    fake_rag_svc = types.SimpleNamespace(llm_client=types.SimpleNamespace(model_answer="Qwen/Qwen2.5-72B"))

    async def _fake_ainvoke(initial_state):
        q = initial_state["stream_queue"]
        await q.put("Support hours are 9-5 UTC.")
        await q.put(None)
        return {"final_answer": "Support hours are 9-5 UTC.", "sources": [], "source_documents": []}

    fake_compiled = MagicMock()
    fake_compiled.ainvoke = AsyncMock(side_effect=_fake_ainvoke)
    fake_builder = MagicMock()
    fake_builder.compile.return_value = fake_compiled

    with patch("app.modules.instant_pdf.integration.conversation_adapter.ConversationPDFAdapter.should_handle", AsyncMock(return_value=False)), \
         patch("app.modules.rag.graph.workflow.build_rag_graph", return_value=fake_builder), \
         patch("app.modules.analytics.repository.AnalyticsRepository.create_query_log", AsyncMock()), \
         patch("app.modules.analytics.repository.AnalyticsRepository.log_usage", AsyncMock()):
        await run_unified_rag_websocket_loop(
            websocket=MagicMock(),
            db=fake_db,
            agent_id=agent_a,
            tenant_id=tenant_a,
            user_id=str(fake_widget_user.id),
            kb_ids=[],
            adapter=_EmbedWSAdapter(),
            chat_service=fake_chat_svc,
            rag_service=fake_rag_svc,
            session_id=session_a,
            attachment_user_id=f"embed_visitor:{shared_raw_visitor}",
        )

    spans = _flush_spans(exporter)
    names = {_obs_name(sp) for sp in spans}
    assert "embed_http_message" in names
    assert "embed_websocket_turn" in names

    # Verify strict privacy & tenant scoping
    serialized = json.dumps([dict(getattr(sp, "attributes", {}) or {}) for sp in spans])
    assert "alice@example.com" not in serialized
    assert shared_raw_visitor not in serialized
    assert "raw-vtoken-should-never-appear" not in serialized
    assert "1234" not in serialized
    http_root = next(sp for sp in spans if _obs_name(sp) == "embed_http_message")
    attrs = dict(http_root.attributes or {})
    expected_anon = _anonymize_embed_visitor(tenant_a, shared_raw_visitor)
    recorded_user = (
        attrs.get("user.id")
        or attrs.get("langfuse.user.id")
        or attrs.get("langfuse.trace.metadata.user_id")
    )
    assert expected_anon in str(recorded_user)
    assert tenant_a in str(attrs.get("langfuse.trace.metadata.tenant_id"))
    assert agent_a in str(attrs.get("langfuse.trace.metadata.agent_id"))
