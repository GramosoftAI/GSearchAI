"""Focused tests for Phase 2 Module 2C: Chats HTTP, ChatService, Memory & Knowledge Flywheel observability."""

from __future__ import annotations

import asyncio
import json
import types
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi import BackgroundTasks, Request
from opentelemetry.sdk.trace.export import SpanExporter, SpanExportResult
import pytest

from app.core.memory.consolidation import MemoryConsolidator
from app.core.memory.personalization import PersonalMemoryService
from app.core.observability import (
    get_active_trace,
    get_langfuse_manager,
    reset_langfuse_config_cache,
    start_trace,
    trace_scope,
)
from app.core.triplet_extractor import TripletExtractionResult
from app.modules.chats.knowledge_service import ChatKnowledgeService
from app.modules.chats.routes import send_message as chat_http_send_message
from app.modules.chats.schemas import SendMessageRequest
from app.modules.chats.service import ChatService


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


def _enable_langfuse(monkeypatch, *, key: str, trace_bg: bool = True, redact_content: bool = False) -> _InMemorySpanExporter:
    monkeypatch.setenv("LANGFUSE_ENABLED", "true")
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", f"pk-lf-{key}")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", f"sk-lf-{key}")
    monkeypatch.setenv("LANGFUSE_BASE_URL", "http://localhost:3000")
    monkeypatch.setenv("LANGFUSE_ENVIRONMENT", "test")
    monkeypatch.setenv("LANGFUSE_REDACT_CONTENT", "true" if redact_content else "false")
    monkeypatch.setenv("LANGFUSE_TRACE_BACKGROUND_JOBS", "true" if trace_bg else "false")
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
async def test_chats_http_route_and_linked_flywheel_background_trace(monkeypatch):
    exporter = _enable_langfuse(monkeypatch, key="chats-http-1", trace_bg=True)

    tenant_id = str(uuid.uuid4())
    user_id = str(uuid.uuid4())
    agent_id = str(uuid.uuid4())
    session_id = str(uuid.uuid4())
    kb_id = str(uuid.uuid4())
    chunk_id = str(uuid.uuid4())
    req_id = f"req-{uuid.uuid4().hex[:10]}"

    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": f"/api/v1/chats/{agent_id}/message",
            "headers": [],
        }
    )
    request.state.tenant_id = tenant_id
    request.state.user_id = user_id
    request.state.request_id = req_id

    body = SendMessageRequest(message="What is our onboarding timeline?", session_id=session_id)
    bg_tasks = BackgroundTasks()

    fake_db = AsyncMock()
    fake_db.commit = AsyncMock()

    class _FakeDBCtx:
        async def __aenter__(self):
            return fake_db

        async def __aexit__(self, *args):
            return False

    fake_session = types.SimpleNamespace(id=session_id, message_count=1)
    fake_user_msg = types.SimpleNamespace(id=str(uuid.uuid4()), position=1)
    fake_asst_msg = types.SimpleNamespace(id=str(uuid.uuid4()), position=2)
    fake_kb = types.SimpleNamespace(id=kb_id, agent_id=agent_id, name="Onboarding.pdf")

    rag_result = {
        "answer": "Onboarding takes 5 business days.",
        "sources": [{"chunk_id": chunk_id, "source": "Onboarding.pdf", "score": 0.9}],
        "context": {"kb_id": kb_id, "kb_name": "Onboarding.pdf"},
        "stats": {"total_chunks": 1, "total_tokens": 20},
        "confidence": 0.9,
    }

    fake_extractor = MagicMock()
    fake_extractor.extract_from_chunk = AsyncMock(
        return_value=TripletExtractionResult(chunk_id=chunk_id, triplets=[])
    )

    with patch("app.modules.chats.routes.AsyncSessionLocal", return_value=_FakeDBCtx()), \
         patch("app.modules.chats.service.ChatRepository.get_session_by_id", AsyncMock(return_value=fake_session)), \
         patch("app.modules.chats.service.ChatRepository.add_message", AsyncMock(side_effect=[fake_user_msg, fake_asst_msg])), \
         patch("app.modules.chats.service._fetch_memory_guidance", AsyncMock(return_value="")), \
         patch("app.modules.chats.service.KnowledgeBaseRepository.list_by_agent", AsyncMock(return_value=([fake_kb], 1))), \
         patch("app.modules.database_knowledgebase.structured_records.hybrid_orchestrator.AgentSourceInventory.has_structured_sources", AsyncMock(return_value=False)), \
         patch("app.modules.chats.service.RAGService.generate_answer", AsyncMock(return_value=rag_result)), \
         patch("app.modules.chats.service._save_memory_turn_background", AsyncMock()), \
         patch("app.modules.chats.knowledge_service.TripletExtractor", return_value=fake_extractor), \
         patch("app.modules.chats.knowledge_service.TripletGraphWriter"):
        res = await chat_http_send_message(
            request=request,
            agent_id=agent_id,
            body=body,
            background_tasks=bg_tasks,
        )
        assert res["data"]["answer"] == "Onboarding takes 5 business days."
        assert get_active_trace() is None

        # Run scheduled Knowledge Flywheel BackgroundTasks task
        assert len(bg_tasks.tasks) == 1
        for task in bg_tasks.tasks:
            await task()

    spans = _flush_spans(exporter)
    names = {_obs_name(sp) for sp in spans}
    assert "chat_http_message" in names
    assert "chat_send_message" in names
    assert "chat_knowledge_flywheel_sync" in names
    assert "flywheel_triplet_extraction" in names

    chat_root = next(sp for sp in spans if _obs_name(sp) == "chat_http_message")
    flywheel_root = next(sp for sp in spans if _obs_name(sp) == "chat_knowledge_flywheel_sync")
    # Background task is an independent trace linked by parent_trace_id
    assert flywheel_root.context.trace_id != chat_root.context.trace_id
    parent_tid_attr = (flywheel_root.attributes or {}).get("langfuse.trace.metadata.parent_trace_id")
    assert format(chat_root.context.trace_id, "032x") in str(parent_tid_attr)


@pytest.mark.asyncio
async def test_chat_service_standalone_memory_and_background_jobs_respect_flags(monkeypatch):
    exporter = _enable_langfuse(monkeypatch, key="chats-svc-bg", trace_bg=True)

    tenant_id = str(uuid.uuid4())
    user_id = str(uuid.uuid4())
    agent_id = str(uuid.uuid4())
    session_id = str(uuid.uuid4())
    kb_id = str(uuid.uuid4())

    fake_db = AsyncMock()
    fake_db.commit = AsyncMock()
    fake_session = types.SimpleNamespace(id=session_id, message_count=1)
    fake_user_msg = types.SimpleNamespace(id=str(uuid.uuid4()), position=1)
    fake_asst_msg = types.SimpleNamespace(id=str(uuid.uuid4()), position=2)
    fake_kb = types.SimpleNamespace(id=kb_id, agent_id=agent_id, name="Policy.pdf")

    bg_tasks = []
    orig_create_task = asyncio.create_task

    def _capture(coro, *args, **kwargs):
        t = orig_create_task(coro, *args, **kwargs)
        bg_tasks.append(t)
        return t

    captured_headers = {}

    class _FakeMemClient:
        async def post(self, url, json=None, headers=None, timeout=None):
            if headers:
                captured_headers[url] = dict(headers)
            resp = MagicMock()
            resp.status_code = 200
            resp.json.return_value = {"guidance_context": "Prefer short answers."}
            return resp

    fake_settings = types.SimpleNamespace(use_triplet_extraction=True, use_personal_memory=True)

    svc = ChatService(db=fake_db, tenant_id=tenant_id)
    with patch("app.modules.chats.service._resolved_memory_api_url", "http://memory-api:8001/api/v1/memory"), \
         patch("app.modules.chats.service._get_memory_http_client", AsyncMock(return_value=_FakeMemClient())), \
         patch.object(svc.chat_repo, "get_session_by_id", AsyncMock(return_value=fake_session)), \
         patch.object(svc.chat_repo, "add_message", AsyncMock(side_effect=[fake_user_msg, fake_asst_msg])), \
         patch.object(svc.kb_repo, "list_by_agent", AsyncMock(return_value=([fake_kb], 1))), \
         patch("app.modules.database_knowledgebase.structured_records.hybrid_orchestrator.AgentSourceInventory.has_structured_sources", AsyncMock(return_value=False)), \
         patch.object(svc.rag_service, "generate_answer", AsyncMock(return_value={"answer": "Policy summary.", "sources": [], "context": {}})), \
         patch("app.core.config.get_settings", return_value=fake_settings), \
         patch("app.modules.chats.service.asyncio.create_task", side_effect=_capture), \
         patch("asyncio.sleep", AsyncMock()), \
         patch.object(MemoryConsolidator, "consolidate_interaction", AsyncMock(return_value={"facts_extracted": 0, "success": True})) as mock_cons, \
         patch.object(PersonalMemoryService, "add_memory", AsyncMock(return_value={"count": 0, "status": "no_info"})) as mock_pm:
        out = await svc.send_message(
            agent_id=agent_id,
            user_id=user_id,
            message="Remember I like concise executive summaries please.",
            session_id=session_id,
            request_id=f"req-{uuid.uuid4().hex[:8]}",
        )
        if bg_tasks:
            await asyncio.gather(*bg_tasks, return_exceptions=True)

    assert out["answer"] == "Policy summary."
    assert any("traceparent" in hdrs for hdrs in captured_headers.values())
    assert mock_cons.await_count == 1
    assert mock_pm.await_count == 1

    spans = _flush_spans(exporter)
    names = {_obs_name(sp) for sp in spans}
    assert "chat_send_message" in names
    assert "memory_save_turn_background" in names

    # Now verify noop parent trace (e.g. Embed with LANGFUSE_TRACE_EMBED=false) blocks Chat & Flywheel spans
    before_count = len(spans)
    noop_trace = start_trace(
        name="embed_http_message",
        module="embed",
        tenant_id=tenant_id,
        user_id=f"embed:{session_id}",
        agent_id=agent_id,
        session_id=session_id,
        enabled_override=False,
    )
    with trace_scope(noop_trace), \
         patch.object(svc.chat_repo, "get_session_by_id", AsyncMock(return_value=fake_session)), \
         patch.object(svc.chat_repo, "add_message", AsyncMock(side_effect=[fake_user_msg, fake_asst_msg])), \
         patch("app.modules.chats.service._fetch_memory_guidance", AsyncMock(return_value="")), \
         patch("app.modules.chats.service._save_memory_turn_background", AsyncMock()), \
         patch.object(svc.kb_repo, "list_by_agent", AsyncMock(return_value=([fake_kb], 1))), \
         patch("app.modules.database_knowledgebase.structured_records.hybrid_orchestrator.AgentSourceInventory.has_structured_sources", AsyncMock(return_value=False)), \
         patch.object(svc.rag_service, "generate_answer", AsyncMock(return_value={"answer": "Embed reply.", "sources": [], "context": {}})), \
         patch("app.core.config.get_settings", return_value=fake_settings), \
         patch.object(MemoryConsolidator, "consolidate_interaction", AsyncMock(return_value={"facts_extracted": 0, "success": True})), \
         patch.object(PersonalMemoryService, "add_memory", AsyncMock(return_value={"count": 0, "status": "no_info"})), \
         patch("app.modules.chats.service.asyncio.create_task", side_effect=_capture):
        out_noop = await svc.send_message(
            agent_id=agent_id,
            user_id=user_id,
            message="Hello widget",
            session_id=session_id,
            request_id=f"req-{uuid.uuid4().hex[:8]}",
        )
        if bg_tasks:
            await asyncio.gather(*bg_tasks, return_exceptions=True)
    assert out_noop["answer"] == "Embed reply."

    # Explicitly test ChatKnowledgeService.run_sync_background with trace_enabled=False
    fake_extractor = MagicMock()
    fake_extractor.extract_from_chunk = AsyncMock(
        return_value=TripletExtractionResult(chunk_id="c1", triplets=[])
    )
    with patch("app.modules.chats.knowledge_service.TripletExtractor", return_value=fake_extractor), \
         patch("app.modules.chats.knowledge_service.TripletGraphWriter"):
        await ChatKnowledgeService.run_sync_background(
            tenant_id=tenant_id,
            session_id=session_id,
            kb_id=kb_id,
            chunk_id=str(uuid.uuid4()),
            user_message="secret@example.com",
            assistant_message="No secrets recorded.",
            trace_enabled=False,
        )

    after_count = len(_flush_spans(exporter))
    assert after_count == before_count
