"""Integration tests for Stage 3.2 Follow-up: Trusted DeepInfra Caller Context Propagation.

Covers all 15 required scenarios:
1. Valid authenticated RAG context reaches mocked DeepInfra transport.
2. Valid WebSocket context reaches mocked DeepInfra transport.
3. Valid Instant PDF context reaches mocked DeepInfra transport.
4. Valid embedding ingestion context reaches mocked DeepInfra transport.
5. Background jobs use actual KB tenant/user/agent ownership (and reject mismatches).
6–10. Missing/blank/sentinel tenant_id, user_id, session_id, agent_id, request_id rejected.
11. Concurrent requests with distinct tenant/user identities never leak context.
12. ContextVar is reset after success.
13. ContextVar is reset after exceptions.
14. Startup probes do not invent identity or bypass enforcement.
15. All failed-context cases result in zero DeepInfra transport calls.

Zero real network calls or credentials; all transport goes through `httpx.MockTransport`.
"""

from __future__ import annotations

import ast
import asyncio
import json
from pathlib import Path
import re
from types import SimpleNamespace
from typing import Any, Dict, List, Optional
from unittest.mock import AsyncMock, MagicMock, patch
import uuid

import httpx
import pytest

from app.core import embeddings as embeddings_mod
from app.core.llm import deepinfra as deepinfra_embed_mod
from app.core.llm import deepinfra_llm as deepinfra_llm_mod
from app.core.llm.deepinfra import DeepInfraEmbeddingClient
from app.core.llm.deepinfra_adapter import DeepInfraProviderAdapter
from app.core.llm.deepinfra_llm import DeepInfraLLMClient
from app.core.llm import deepinfra_runtime as rt_mod
from app.core.llm.deepinfra_runtime import (
    build_trusted_privacy_context,
    get_active_privacy_context,
    privacy_request_context,
    resolve_privacy_context,
)
from app.core.llm.gateway import (
    EgressContextValidationError,
    ProviderRegistry,
    UniversalAIGatewayClient,
)
from app.modules.privacy_gateway import PrivacyGateway, PrivacyGatewayConfig, PrivacyRequestContext

MOCK_BASE_URL = "https://mock.deepinfra.local/v1/openai"
MOCK_API_KEY = "di-synth-caller-prop-key-000"


class _SSEBytes(httpx.AsyncByteStream):
    def __init__(self, lines: List[str]) -> None:
        self._lines = lines

    async def __aiter__(self):
        for line in self._lines:
            yield (line + "\n").encode("utf-8")

    async def aclose(self) -> None:
        return None


class _RecordingGatewayClient(UniversalAIGatewayClient):
    """Real UniversalAIGatewayClient that records validated caller PrivacyRequestContexts."""

    def __init__(self, *args, recorded_contexts: List[PrivacyRequestContext], **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._recorded_contexts = recorded_contexts

    async def generate_text(self, request, *, db=None):
        self._recorded_contexts.append(request.context)
        return await super().generate_text(request, db=db)

    async def generate_with_usage(self, request, *, db=None):
        self._recorded_contexts.append(request.context)
        return await super().generate_with_usage(request, db=db)

    async def stream_text(self, request, *, db=None):
        self._recorded_contexts.append(request.context)
        async for ev in super().stream_text(request, db=db):
            yield ev

    async def generate_embeddings(self, request, *, db=None):
        self._recorded_contexts.append(request.context)
        return await super().generate_embeddings(request, db=db)

    async def rerank_documents(self, request, *, db=None):
        self._recorded_contexts.append(request.context)
        return await super().rerank_documents(request, db=db)


def _install_mock_gateway(monkeypatch):
    """Install a real UniversalAIGatewayClient backed by httpx.MockTransport globally."""
    wire_requests: List[httpx.Request] = []
    recorded_contexts: List[PrivacyRequestContext] = []

    async def _handler(request: httpx.Request) -> httpx.Response:
        wire_requests.append(request)
        path = request.url.path
        body = json.loads((await request.aread()).decode("utf-8") or "{}")

        if path.endswith("/embeddings"):
            inp = body.get("input", [])
            items = inp if isinstance(inp, list) else [inp]
            dim = int(getattr(embeddings_mod.settings, "embedding_dimension", 1024))
            vec = [0.1 if j % 2 == 0 else 0.2 for j in range(dim)]
            data = [
                {"object": "embedding", "index": i, "embedding": vec}
                for i in range(len(items))
            ]
            return httpx.Response(
                200,
                json={"object": "list", "data": data, "model": body.get("model"), "usage": {"prompt_tokens": 5}},
            )

        if "rerank" in path:
            docs = body.get("documents", [])
            return httpx.Response(
                200,
                json={
                    "results": [
                        {"index": i, "relevance_score": 0.9 - (i * 0.1)}
                        for i in range(len(docs))
                    ],
                    "usage": {"prompt_tokens": 7},
                },
            )

        if body.get("stream"):
            model_name = body.get("model", "mock-model")
            sse_lines = [
                f'data: {json.dumps({"id": "chatcmpl-s", "model": model_name, "choices": [{"index": 0, "delta": {"content": "Hello "}, "finish_reason": None}]})}',
                f'data: {json.dumps({"id": "chatcmpl-s", "model": model_name, "choices": [{"index": 0, "delta": {"content": "grounded."}, "finish_reason": "stop"}]})}',
                f'data: {json.dumps({"id": "chatcmpl-s", "model": model_name, "choices": [], "usage": {"prompt_tokens": 6, "completion_tokens": 2, "total_tokens": 8}})}',
                "data: [DONE]",
                "",
            ]
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                stream=_SSEBytes(sse_lines),
            )

        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-1",
                "model": body.get("model", "mock-model"),
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "Verified answer."},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 6, "completion_tokens": 2, "total_tokens": 8},
            },
        )

    transport = httpx.MockTransport(_handler)
    shared_async_client = httpx.AsyncClient(transport=transport)

    async def _get_llm_client():
        return shared_async_client

    def _get_embed_client(_timeout: float):
        return shared_async_client

    gw = PrivacyGateway(PrivacyGatewayConfig(enabled=True, persistent_mappings_enabled=False))
    adapter = DeepInfraProviderAdapter(
        api_key_provider=lambda: MOCK_API_KEY,
        base_url_provider=lambda: MOCK_BASE_URL,
        http_client_getter=_get_llm_client,
        embedding_http_client_getter=_get_embed_client,
    )
    registry = ProviderRegistry()
    registry.register(adapter)
    client = _RecordingGatewayClient(
        privacy_gateway=gw,
        registry=registry,
        recorded_contexts=recorded_contexts,
    )

    monkeypatch.setattr(rt_mod, "_shared_deepinfra_gateway_client", client)
    monkeypatch.setattr(rt_mod, "get_deepinfra_gateway_client", lambda: client)
    monkeypatch.setattr(embeddings_mod.settings, "use_real_embeddings", True, raising=False)
    embeddings_mod.EmbeddingGenerator._query_cache.clear()
    # Prevent background DB usage logging tasks in unit tests
    monkeypatch.setattr(DeepInfraLLMClient, "_log_usage_to_db", AsyncMock(return_value=None))
    # Clear singleton client cache so patched runtime is always picked up
    deepinfra_llm_mod._client = None
    DeepInfraLLMClient._instance = None
    embeddings_mod._deepinfra_client = None
    return wire_requests, recorded_contexts, shared_async_client


# ---------------------------------------------------------------------------
# Tests 1–5: Valid caller context reaches mocked DeepInfra transport
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_1_valid_authenticated_rag_context_reaches_transport(monkeypatch):
    wire, ctxs, http_client = _install_mock_gateway(monkeypatch)
    try:
        from app.modules.rag.graph.nodes import generation_node as gen_mod
        from app.modules.rag.graph.nodes import retrieval_node as ret_mod
        from app.modules.rag.service import RAGService

        tenant_id = str(uuid.uuid4())
        user_id = str(uuid.uuid4())
        agent_id = str(uuid.uuid4())
        session_id = str(uuid.uuid4())
        req_id = f"req-{uuid.uuid4().hex[:10]}"

        # Direct _generate_answer_llm with explicit privacy_context
        svc = RAGService.__new__(RAGService)
        svc.tenant_id = tenant_id
        svc.llm_client = DeepInfraLLMClient()
        rag_ctx = build_trusted_privacy_context(
            request_id=req_id,
            tenant_id=tenant_id,
            user_id=user_id,
            session_id=session_id,
            agent_id=agent_id,
            source_module="rag_service",
            purpose="rag_generate_answer",
        )
        llm_resp = await svc._generate_answer_llm(
            query="What is the policy?",
            context="Policy states 30 days notice.",
            tenant_id=tenant_id,
            agent_id=agent_id,
            privacy_context=rag_ctx,
        )
        assert "Verified answer." in llm_resp.answer
        assert len(wire) == 1
        assert ctxs[-1].tenant_id == tenant_id
        assert ctxs[-1].user_id == user_id
        assert ctxs[-1].session_id == session_id
        assert ctxs[-1].agent_id == agent_id
        assert ctxs[-1].request_id == req_id

        # generation_node streaming with GraphState containing verified identity + request_id
        state = {
            "query": "Summarize attached notes",
            "tenant_id": tenant_id,
            "user_id": user_id,
            "session_id": session_id,
            "agent_id": agent_id,
            "request_id": req_id,
            "source_module": "rag_websocket",
            "system_prompt": "Be concise.",
            "retrieved_chunks": [],
        }
        monkeypatch.setattr(gen_mod, "build_system_prompt", AsyncMock(return_value=("Be concise.", "Helpful")))
        res = await gen_mod.generation_node(state)
        assert "Hello grounded." in res["final_answer"]
        assert len(wire) == 2
        assert ctxs[-1].tenant_id == tenant_id
        assert ctxs[-1].user_id == user_id
        assert ctxs[-1].session_id == session_id
        assert ctxs[-1].agent_id == agent_id
        assert ctxs[-1].request_id == req_id
        assert ctxs[-1].source_module == "rag_websocket"

        # retrieval_node embedding with GraphState
        monkeypatch.setattr(ret_mod, "RAGPipeline", MagicMock())
        fake_db_cm = MagicMock()
        fake_db_cm.__aenter__ = AsyncMock(return_value=MagicMock())
        fake_db_cm.__aexit__ = AsyncMock(return_value=None)
        with patch("app.core.database.get_db_with_tenant", return_value=fake_db_cm):
            await embeddings_mod.EmbeddingGenerator.generate_embedding_with_usage(
                "search policy",
                is_query=True,
                privacy_context=build_trusted_privacy_context(
                    request_id=req_id,
                    tenant_id=tenant_id,
                    user_id=user_id,
                    session_id=session_id,
                    agent_id=agent_id,
                    source_module="rag_graph",
                    purpose="rag_query_embedding",
                ),
            )
        assert len(wire) == 3
        assert ctxs[-1].purpose == "rag_query_embedding"
        assert get_active_privacy_context() is None
    finally:
        await http_client.aclose()


@pytest.mark.asyncio
async def test_2_valid_websocket_context_reaches_transport(monkeypatch):
    wire, ctxs, http_client = _install_mock_gateway(monkeypatch)
    try:
        from app.modules.rag import websocket_core as ws_core
        from app.modules.rag.graph.nodes import generation_node as gen_mod

        tenant_id = str(uuid.uuid4())
        user_id = str(uuid.uuid4())
        agent_id = str(uuid.uuid4())
        session_id = str(uuid.uuid4())

        sent_events = []
        raw_messages = iter([{"query": "Hello from WS", "session_id": session_id}])

        class _FakeAdapter:
            channel = "websocket"

            async def receive(self, _ws):
                try:
                    return next(raw_messages)
                except StopIteration:
                    from fastapi import WebSocketDisconnect
                    raise WebSocketDisconnect()

            async def send(self, _ws, event):
                sent_events.append(event)

            async def send_error(self, _ws, msg):
                sent_events.append(SimpleNamespace(type="error", error_detail=msg))

        class _FakeGraph:
            async def ainvoke(self, initial_state):
                # Inside LangGraph task, generation_node must see valid identity & ContextVar
                active = get_active_privacy_context()
                assert active is not None
                assert active.tenant_id == tenant_id
                assert active.user_id == user_id
                assert active.session_id == session_id
                assert active.agent_id == agent_id
                assert initial_state["request_id"].startswith("ws-")
                monkeypatch.setattr(gen_mod, "build_system_prompt", AsyncMock(return_value=("Sys", "Help")))
                out = await gen_mod.generation_node({**initial_state, "system_prompt": "Sys", "retrieved_chunks": []})
                return {"final_answer": out["final_answer"], "sources": []}

        class _FakeBuilder:
            def compile(self):
                return _FakeGraph()

        chat_repo = MagicMock()
        chat_repo.add_message = AsyncMock(return_value=SimpleNamespace(id=uuid.uuid4()))
        chat_repo.get_recent_messages = AsyncMock(return_value=[])
        chat_service = SimpleNamespace(chat_repo=chat_repo, _format_memory_context=lambda **_kw: None)
        rag_service = SimpleNamespace(llm_client=DeepInfraLLMClient())
        db = MagicMock()
        db.commit = AsyncMock(return_value=None)
        db.rollback = AsyncMock(return_value=None)

        with (
            patch("app.modules.instant_pdf.integration.conversation_adapter.ConversationPDFAdapter.should_handle", AsyncMock(return_value=False)),
            patch("app.modules.rag.graph.workflow.build_rag_graph", return_value=_FakeBuilder()),
            patch("app.modules.analytics.repository.AnalyticsRepository", side_effect=RuntimeError("skip analytics")),
        ):
            await ws_core.run_unified_rag_websocket_loop(
                websocket=MagicMock(),
                db=db,
                agent_id=agent_id,
                tenant_id=tenant_id,
                user_id=user_id,
                kb_ids=[],
                adapter=_FakeAdapter(),
                chat_service=chat_service,
                rag_service=rag_service,
                session_id=session_id,
            )

        assert len(wire) == 1
        assert len(ctxs) == 1
        assert ctxs[0].tenant_id == tenant_id
        assert ctxs[0].user_id == user_id
        assert ctxs[0].session_id == session_id
        assert ctxs[0].agent_id == agent_id
        assert ctxs[0].source_module == "rag_websocket"
        assert ctxs[0].request_id.startswith("ws-")
        assert get_active_privacy_context() is None
    finally:
        await http_client.aclose()


@pytest.mark.asyncio
async def test_3_valid_instant_pdf_context_reaches_transport(monkeypatch):
    wire, ctxs, http_client = _install_mock_gateway(monkeypatch)
    try:
        from app.modules.instant_pdf.config import InstantPDFConfig, PrivacyPolicyConfig
        from app.modules.instant_pdf.context.lifecycle import EphemeralChunk, EphemeralDocumentContext
        from app.modules.instant_pdf.intelligence.qa_engine import EphemeralQAEngine
        from app.modules.instant_pdf.processing.manager import ProcessingManager

        tenant_id = str(uuid.uuid4())
        user_id = str(uuid.uuid4())
        agent_id = str(uuid.uuid4())
        session_id = str(uuid.uuid4())
        doc_id = f"ephem-{uuid.uuid4().hex[:8]}"
        req_id = f"pdf-req-{uuid.uuid4().hex[:8]}"

        dim = int(getattr(embeddings_mod.settings, "embedding_dimension", 1024))
        expected_vec = [0.1 if j % 2 == 0 else 0.2 for j in range(dim)]
        chunk = EphemeralChunk(
            chunk_id="c1",
            doc_id=doc_id,
            filename="policy.pdf",
            page_number=1,
            chunk_index=0,
            content="Quarterly budget cap is 50000 USD.",
            tokens=["quarterly", "budget", "cap", "50000", "usd"],
            embedding=list(expected_vec),
        )
        doc = EphemeralDocumentContext(
            doc_id=doc_id,
            tenant_id=tenant_id,
            user_id=user_id,
            session_id=session_id,
            agent_id=agent_id,
            filename="policy.pdf",
            file_size_bytes=1234,
            page_count=1,
            chunks=[chunk],
            has_embeddings=True,
        )

        # Processing manager batch embedding uses real doc ownership
        ok = await ProcessingManager._compute_ephemeral_embeddings([chunk], doc_ctx=doc, doc_id=doc_id)
        assert ok is True
        assert chunk.embedding == expected_vec
        assert ctxs[-1].tenant_id == tenant_id
        assert ctxs[-1].user_id == user_id
        assert ctxs[-1].session_id == session_id
        assert ctxs[-1].agent_id == agent_id
        assert ctxs[-1].source_module == "instant_pdf_ingestion"

        # QA engine streaming answer with explicit request_id + real doc agent_id
        cfg = InstantPDFConfig(
            privacy=PrivacyPolicyConfig(
                strict_local_only=False,
                allow_external_embeddings=True,
                allow_external_reranking=False,
            )
        )
        qa = EphemeralQAEngine(config=cfg)
        token_stream, citations, _ = await qa.stream_answer(
            query="budget cap",
            docs=[doc],
            request_id=req_id,
        )
        assert citations
        tokens = [t async for t in token_stream]
        assert "".join(tokens) == "Hello grounded."
        # Embedding call + stream_answer call both recorded with exact real identity
        assert ctxs[-2].source_module == "instant_pdf"
        assert ctxs[-2].purpose == "instant_pdf_query_embedding"
        assert ctxs[-2].request_id == req_id
        assert ctxs[-1].source_module == "instant_pdf"
        assert ctxs[-1].purpose == "instant_pdf_stream_answer"
        assert ctxs[-1].request_id == req_id
        assert ctxs[-1].agent_id == agent_id
        assert len(wire) == 3
    finally:
        await http_client.aclose()


@pytest.mark.asyncio
async def test_4_valid_embedding_ingestion_context_reaches_transport(monkeypatch):
    wire, ctxs, http_client = _install_mock_gateway(monkeypatch)
    try:
        from app.modules.knowledge_bases.kb_summary import generate_kb_summary_embedding

        kb_id = uuid.uuid4()
        tenant_id = uuid.uuid4()
        user_id = uuid.uuid4()
        agent_id = uuid.uuid4()

        kb_obj = SimpleNamespace(
            id=kb_id,
            tenant_id=tenant_id,
            user_id=user_id,
            agent_id=agent_id,
            name="HR Handbook",
            dataset_schema=None,
            summary_embedding=None,
        )

        exec_results = [
            MagicMock(scalar_one_or_none=lambda: kb_obj),
            MagicMock(scalars=lambda: MagicMock(all=lambda: ["Annual leave policy is 24 days."])),
        ]
        db = MagicMock()
        db.execute = AsyncMock(side_effect=exec_results)
        db.add = MagicMock()
        db.commit = AsyncMock(return_value=None)
        db.rollback = AsyncMock(return_value=None)

        await generate_kb_summary_embedding(str(kb_id), db)

        dim = int(getattr(embeddings_mod.settings, "embedding_dimension", 1024))
        assert kb_obj.summary_embedding == [0.1 if j % 2 == 0 else 0.2 for j in range(dim)]
        assert len(wire) == 2
        for c in ctxs:
            assert c.tenant_id == str(tenant_id)
            assert c.user_id == str(user_id)
            assert c.agent_id == str(agent_id)
            assert c.session_id == f"kb-summary-{kb_id}"
            assert c.request_id == f"kb-summary-{kb_id}"
            assert c.source_module == "kb_summary"
    finally:
        await http_client.aclose()


@pytest.mark.asyncio
async def test_5_background_embedding_job_uses_real_ownership_and_rejects_mismatch(monkeypatch):
    wire, ctxs, http_client = _install_mock_gateway(monkeypatch)
    try:
        from app.worker.jobs import embedding as emb_job_mod

        kb_id = uuid.uuid4()
        tenant_id = uuid.uuid4()
        user_id = uuid.uuid4()
        agent_id = uuid.uuid4()
        kb_obj = SimpleNamespace(
            id=kb_id,
            tenant_id=tenant_id,
            user_id=user_id,
            agent_id=agent_id,
            name="Ops Guide",
            metadata_json={},
        )

        db = MagicMock()
        db.execute = AsyncMock(return_value=MagicMock(scalar_one_or_none=lambda: kb_obj))
        db.add = MagicMock()
        db.commit = AsyncMock(return_value=None)

        db_cm = MagicMock()
        db_cm.__aenter__ = AsyncMock(return_value=db)
        db_cm.__aexit__ = AsyncMock(return_value=None)
        redis = MagicMock()
        redis.enqueue_job = AsyncMock(return_value=None)

        monkeypatch.setattr(emb_job_mod, "AsyncSessionLocal", lambda: db_cm)

        result = await emb_job_mod.embedding_job(
            {"redis": redis, "job_id": "arq-job-42"},
            str(kb_id),
            str(tenant_id),
            [{"text": "Service SLA is 99.9%", "chunk_index": 0}],
        )
        assert result["embedded_chunks"] == 1
        assert len(wire) == 1
        assert ctxs[0].tenant_id == str(tenant_id)
        assert ctxs[0].user_id == str(user_id)
        assert ctxs[0].agent_id == str(agent_id)
        assert ctxs[0].session_id == f"ingestion-{kb_id}"
        assert ctxs[0].request_id == "embjob-arq-job-42"
        assert ctxs[0].source_module == "embedding_worker"

        # Tenant mismatch must fail closed with zero additional transport calls
        with pytest.raises(PermissionError, match="Tenant mismatch"):
            await emb_job_mod.embedding_job(
                {"redis": redis, "job_id": "arq-job-99"},
                str(kb_id),
                str(uuid.uuid4()),
                [{"text": "Cross-tenant attempt", "chunk_index": 0}],
            )
        assert len(wire) == 1
    finally:
        await http_client.aclose()


# ---------------------------------------------------------------------------
# Tests 6–10 & 15: Missing/sentinel identity fields rejected (0 transport calls)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "missing_field",
    ["tenant_id", "user_id", "session_id", "agent_id", "request_id"],
)
@pytest.mark.asyncio
async def test_6_to_10_missing_identity_field_rejected_zero_transport_calls(monkeypatch, missing_field):
    wire, _, http_client = _install_mock_gateway(monkeypatch)
    try:
        fields = {
            "request_id": f"req-{uuid.uuid4().hex[:8]}",
            "tenant_id": str(uuid.uuid4()),
            "user_id": str(uuid.uuid4()),
            "session_id": str(uuid.uuid4()),
            "agent_id": str(uuid.uuid4()),
            "source_module": "unit_test",
            "purpose": "negative_check",
        }
        fields[missing_field] = None

        with pytest.raises(EgressContextValidationError) as exc_info:
            build_trusted_privacy_context(**fields)
        assert missing_field in exc_info.value.missing_fields

        # Direct DeepInfra calls without bound context also fail closed with 0 wire calls
        llm = DeepInfraLLMClient()
        with pytest.raises(EgressContextValidationError):
            await llm.generate_cloud("hello")
        with pytest.raises(EgressContextValidationError):
            await embeddings_mod.EmbeddingGenerator.generate_embedding("hello", is_query=True)

        assert len(wire) == 0
    finally:
        await http_client.aclose()


@pytest.mark.parametrize(
    "bad_value",
    [
        "",
        "   ",
        "default",
        "DEFAULT",
        "ephemeral",
        "unknown",
        "anonymous",
        "system",
        "00000000-0000-0000-0000-000000000000",
    ],
)
@pytest.mark.asyncio
async def test_15_forbidden_sentinels_and_default_agent_rejected_zero_transport_calls(monkeypatch, bad_value):
    wire, _, http_client = _install_mock_gateway(monkeypatch)
    try:
        with pytest.raises(EgressContextValidationError):
            build_trusted_privacy_context(
                request_id="req-1",
                tenant_id=str(uuid.uuid4()),
                user_id=str(uuid.uuid4()),
                session_id=str(uuid.uuid4()),
                agent_id=bad_value,
                source_module="unit_test",
                purpose="sentinel_check",
            )

        # EphemeralDocumentContext.agent_id is mandatory (no "default" dataclass fallback)
        from app.modules.instant_pdf.context.lifecycle import EphemeralChunk, EphemeralDocumentContext
        from app.modules.instant_pdf.processing.manager import ProcessingManager

        with pytest.raises(TypeError):
            EphemeralDocumentContext(
                doc_id="d0",
                tenant_id=str(uuid.uuid4()),
                user_id=str(uuid.uuid4()),
                session_id=str(uuid.uuid4()),
                filename="a.pdf",
                file_size_bytes=10,
                page_count=1,
            )

        # Even if explicitly constructed with sentinel "default", external embedding MUST fail closed
        doc = EphemeralDocumentContext(
            doc_id="d1",
            tenant_id=str(uuid.uuid4()),
            user_id=str(uuid.uuid4()),
            session_id=str(uuid.uuid4()),
            agent_id="default",
            filename="a.pdf",
            file_size_bytes=10,
            page_count=1,
        )
        chunk = EphemeralChunk(chunk_id="c1", doc_id="d1", filename="a.pdf", page_number=1, chunk_index=0, content="x")
        with pytest.raises(EgressContextValidationError):
            await ProcessingManager._compute_ephemeral_embeddings([chunk], doc_ctx=doc, doc_id="d1")

        # execute_rag with no user_id and no agent.user_id must NOT use all-zero UUID
        from app.modules.rag.service import execute_rag

        fake_agent = SimpleNamespace(id=uuid.uuid4(), user_id=None)
        fake_kb = SimpleNamespace(id=uuid.uuid4(), agent_id=fake_agent.id)
        fake_session = SimpleNamespace(id=uuid.uuid4(), message_count=0)
        fake_msg = SimpleNamespace(id=uuid.uuid4())
        db = MagicMock()
        db.commit = AsyncMock(return_value=None)

        with (
            patch("app.modules.rag.service.AgentRepository") as mock_ar,
            patch("app.modules.rag.service.KnowledgeBaseRepository") as mock_kr,
            patch("app.modules.chats.repository.ChatRepository") as mock_cr,
        ):
            mock_ar.return_value.get_by_id = AsyncMock(return_value=fake_agent)
            mock_kr.return_value.list_by_agent = AsyncMock(return_value=([fake_kb], 1))
            mock_cr.return_value.get_session_by_id = AsyncMock(return_value=fake_session)
            mock_cr.return_value.add_message = AsyncMock(return_value=fake_msg)
            mock_cr.return_value.get_recent_messages = AsyncMock(return_value=[])
            with pytest.raises(EgressContextValidationError):
                await execute_rag(
                    db=db,
                    tenant_id=str(uuid.uuid4()),
                    agent_id=str(fake_agent.id),
                    query="Tell me about the revenue numbers",
                    session_id=str(fake_session.id),
                    user_id=None,
                    enable_memory=False,
                    request_id="req-exec-1",
                )

        assert len(wire) == 0
    finally:
        await http_client.aclose()


@pytest.mark.asyncio
async def test_15_ai_gateway_errors_are_not_swallowed_in_callers(monkeypatch):
    wire, _, http_client = _install_mock_gateway(monkeypatch)
    try:
        from app.modules.instant_pdf.intelligence.reranker import EphemeralReranker
        from app.modules.instant_pdf.intelligence.retriever import EphemeralHybridRetriever, RetrievedCandidate
        from app.modules.instant_pdf.context.lifecycle import EphemeralChunk
        from app.modules.instant_pdf.config import InstantPDFConfig, PrivacyPolicyConfig
        from app.modules.rag.service import RAGService

        # _generate_answer_llm must re-raise EgressContextValidationError instead of template fallback
        svc = RAGService.__new__(RAGService)
        svc.tenant_id = str(uuid.uuid4())
        svc.llm_client = DeepInfraLLMClient()
        with pytest.raises(EgressContextValidationError):
            await svc._generate_answer_llm(
                query="secret?",
                context="Some context.",
                tenant_id=svc.tenant_id,
                agent_id=str(uuid.uuid4()),
            )

        # Retriever must re-raise AIGatewayError instead of BM25-only fallback
        ret = EphemeralHybridRetriever()
        with pytest.raises(EgressContextValidationError):
            await ret._embed_query("query", privacy_context=None)

        # Reranker must re-raise AIGatewayError instead of RRF fallback
        cfg = InstantPDFConfig(privacy=PrivacyPolicyConfig(strict_local_only=False, allow_external_reranking=True))
        reranker = EphemeralReranker(config=cfg)
        c1 = RetrievedCandidate(chunk=EphemeralChunk("1", "d", "f.pdf", 1, 0, "a"), doc_page_count=1)
        c2 = RetrievedCandidate(chunk=EphemeralChunk("2", "d", "f.pdf", 1, 1, "b"), doc_page_count=1)
        with patch("app.core.config.get_settings", return_value=SimpleNamespace(model_reranker="Qwen/Qwen3-Reranker-4B")):
            with pytest.raises(EgressContextValidationError):
                await reranker.rerank("query", [c1, c2], privacy_context=None)

        assert len(wire) == 0
    finally:
        await http_client.aclose()


# ---------------------------------------------------------------------------
# Test 11: Concurrent requests with distinct tenant/user never leak context
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_11_concurrent_distinct_tenant_user_contexts_never_leak(monkeypatch):
    wire, ctxs, http_client = _install_mock_gateway(monkeypatch)
    try:
        llm = DeepInfraLLMClient()
        barrier = asyncio.Event()
        observed_in_task: Dict[str, PrivacyRequestContext] = {}

        async def _run_tenant(label: str, tenant_id: str, user_id: str, session_id: str, agent_id: str):
            ctx = build_trusted_privacy_context(
                request_id=f"req-{label}",
                tenant_id=tenant_id,
                user_id=user_id,
                session_id=session_id,
                agent_id=agent_id,
                source_module="concurrency_test",
                purpose="tenant_isolation",
            )
            with privacy_request_context(ctx):
                if label == "A":
                    await barrier.wait()
                else:
                    await asyncio.sleep(0.01)
                    barrier.set()
                await llm.generate_cloud(f"Query from {label}")
                await embeddings_mod.EmbeddingGenerator.generate_embedding(f"embed {label}", is_query=True)
                active = get_active_privacy_context()
                assert active is not None
                observed_in_task[label] = active
            assert get_active_privacy_context() is None

        t_a, u_a, s_a, a_a = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
        t_b, u_b, s_b, a_b = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())

        await asyncio.gather(
            _run_tenant("A", t_a, u_a, s_a, a_a),
            _run_tenant("B", t_b, u_b, s_b, a_b),
        )

        assert observed_in_task["A"].tenant_id == t_a
        assert observed_in_task["A"].user_id == u_a
        assert observed_in_task["B"].tenant_id == t_b
        assert observed_in_task["B"].user_id == u_b

        by_req = {}
        for c in ctxs:
            by_req.setdefault(c.request_id, set()).add((c.tenant_id, c.user_id, c.session_id, c.agent_id))
        assert by_req["req-A"] == {(t_a, u_a, s_a, a_a)}
        assert by_req["req-B"] == {(t_b, u_b, s_b, a_b)}
        assert len(wire) == 4
        assert get_active_privacy_context() is None
    finally:
        await http_client.aclose()


# ---------------------------------------------------------------------------
# Tests 12 & 13: ContextVar reset after success and after exceptions
# ---------------------------------------------------------------------------


def test_12_and_13_contextvar_reset_after_success_and_exception():
    assert get_active_privacy_context() is None
    ctx = build_trusted_privacy_context(
        request_id="req-ok",
        tenant_id=str(uuid.uuid4()),
        user_id=str(uuid.uuid4()),
        session_id=str(uuid.uuid4()),
        agent_id=str(uuid.uuid4()),
        source_module="unit_test",
        purpose="reset_check",
    )

    with privacy_request_context(ctx) as active:
        assert active == ctx
        assert get_active_privacy_context() == ctx
    assert get_active_privacy_context() is None

    with pytest.raises(RuntimeError, match="boom"):
        with privacy_request_context(ctx):
            assert get_active_privacy_context() == ctx
            raise RuntimeError("boom")
    assert get_active_privacy_context() is None

    with pytest.raises(EgressContextValidationError):
        resolve_privacy_context(None)


# ---------------------------------------------------------------------------
# Test 14: Startup probes do not invent identity or bypass enforcement
# ---------------------------------------------------------------------------


def test_14_startup_probe_skips_external_calls_without_inventing_identity():
    main_path = Path("app/main.py")
    src = main_path.read_text(encoding="utf-8")
    tree = ast.parse(src)

    # Confirm no EmbeddingGenerator warmup probe or direct httpx keep-warm POST remains in app/main.py
    assert "embedding warmup probe at startup" not in src
    assert "keep_warm_embedding_model" not in src
    assert "keep-warm ping" not in src
    assert "Skipping external startup embedding warmup probe" in src

    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if node.func.attr == "generate_embedding":
                pytest.fail("app/main.py must not invoke EmbeddingGenerator.generate_embedding at startup")
            if node.func.attr == "AsyncClient" and isinstance(node.func.value, ast.Name) and node.func.value.id == "httpx":
                pytest.fail("app/main.py must not instantiate direct httpx.AsyncClient for startup warmup")


# ---------------------------------------------------------------------------
# Stage 3.2 Final Correction: Nested ContextVar Reset & REST RAG Route Lifecycle
# ---------------------------------------------------------------------------


def test_16_nested_contextvar_restores_parent_and_propagates_reset_errors():
    from app.core.llm.deepinfra_runtime import bind_privacy_context, reset_privacy_context

    assert get_active_privacy_context() is None
    ctx_outer = build_trusted_privacy_context(
        request_id="req-outer",
        tenant_id=str(uuid.uuid4()),
        user_id=str(uuid.uuid4()),
        session_id=str(uuid.uuid4()),
        agent_id=str(uuid.uuid4()),
        source_module="unit_test",
        purpose="outer_scope",
    )
    ctx_inner = build_trusted_privacy_context(
        request_id="req-inner",
        tenant_id=str(uuid.uuid4()),
        user_id=str(uuid.uuid4()),
        session_id=str(uuid.uuid4()),
        agent_id=str(uuid.uuid4()),
        source_module="unit_test",
        purpose="inner_scope",
    )

    # Normal nested scopes restore parent, then clear completely
    with privacy_request_context(ctx_outer):
        assert get_active_privacy_context() == ctx_outer
        with privacy_request_context(ctx_inner):
            assert get_active_privacy_context() == ctx_inner
        assert get_active_privacy_context() == ctx_outer
    assert get_active_privacy_context() is None

    # Exception inside nested scope restores parent in outer block and clears on outer exit
    with privacy_request_context(ctx_outer):
        with pytest.raises(ValueError, match="inner_boom"):
            with privacy_request_context(ctx_inner):
                assert get_active_privacy_context() == ctx_inner
                raise ValueError("inner_boom")
        assert get_active_privacy_context() == ctx_outer
    assert get_active_privacy_context() is None

    # Uncaught exception escaping both scopes clears all state cleanly
    with pytest.raises(ValueError, match="outer_boom"):
        with privacy_request_context(ctx_outer):
            with privacy_request_context(ctx_inner):
                raise ValueError("outer_boom")
    assert get_active_privacy_context() is None

    # reset_privacy_context must NOT silently swallow invalid or double-reset errors
    tok = bind_privacy_context(ctx_outer)
    reset_privacy_context(tok)
    assert get_active_privacy_context() is None
    with pytest.raises(RuntimeError):
        reset_privacy_context(tok)
    with pytest.raises(TypeError):
        reset_privacy_context("not-a-token")  # type: ignore[arg-type]


def _build_rest_rag_test_app(
    monkeypatch,
    *,
    agents_by_key: Dict[tuple[str, str], Any],
    kbs_by_agent: Dict[tuple[str, str], List[Any]],
    sessions_by_id: Dict[str, Any],
):
    from fastapi import FastAPI
    from fastapi.responses import JSONResponse
    from app.core.database import get_db
    from app.modules.rag import routes as rag_routes
    from app.modules.rag.pipeline import RAGContext, RAGPipeline, RetrievedChunk

    app = FastAPI()

    @app.middleware("http")
    async def _test_auth_middleware(request, call_next):
        hdr_t = request.headers.get("X-Test-Tenant-ID")
        hdr_u = request.headers.get("X-Test-User-ID")
        hdr_r = request.headers.get("X-Test-Request-ID")
        if hdr_t is not None:
            request.state.tenant_id = hdr_t
        if hdr_u is not None:
            request.state.user_id = hdr_u
        if hdr_r is not None:
            request.state.request_id = hdr_r
        return await call_next(request)

    app.include_router(rag_routes.router)

    fake_db = MagicMock()
    fake_db.expunge = MagicMock()
    fake_db.commit = AsyncMock(return_value=None)
    fake_db.rollback = AsyncMock(return_value=None)
    fake_db.add = MagicMock()
    fake_db.execute = AsyncMock(return_value=MagicMock(scalars=lambda: MagicMock(all=lambda: [])))

    async def _override_get_db():
        yield fake_db

    app.dependency_overrides[get_db] = _override_get_db

    created_sessions: List[Any] = []

    class _FakeAgentRepo:
        def __init__(self, _db, tenant_id: str) -> None:
            self.tenant_id = str(tenant_id)

        async def get_by_id(self, agent_id: str, user_id: Optional[str] = None):
            ag = agents_by_key.get((self.tenant_id, str(agent_id)))
            if ag is None:
                return None
            if user_id and str(ag.user_id) != str(user_id):
                return None
            return ag

    class _FakeChatRepo:
        def __init__(self, _db, tenant_id: str) -> None:
            self.tenant_id = str(tenant_id)

        async def get_session_by_id(self, session_id: str):
            sess = sessions_by_id.get(str(session_id))
            if sess is None or str(sess.tenant_id) != self.tenant_id:
                return None
            return sess

        async def create_session(
            self,
            agent_id: str,
            user_id: str,
            title: str = "New Conversation",
            session_id: Optional[str] = None,
        ):
            new_id = str(session_id or uuid.uuid4())
            sess = SimpleNamespace(
                id=uuid.UUID(new_id),
                tenant_id=uuid.UUID(self.tenant_id),
                user_id=uuid.UUID(str(user_id)),
                agent_id=uuid.UUID(str(agent_id)),
                title=title,
                is_active=True,
                message_count=0,
            )
            sessions_by_id[new_id] = sess
            created_sessions.append(sess)
            return sess

    class _FakeKBRepo:
        def __init__(self, _db, tenant_id: str) -> None:
            self.tenant_id = str(tenant_id)

        async def list_by_agent(self, agent_id: str, limit: int = 10):
            items = kbs_by_agent.get((self.tenant_id, str(agent_id)), [])
            return items[:limit], len(items)

        async def get_by_id(self, kb_id: str):
            for (t_id, _), kbs in kbs_by_agent.items():
                if t_id != self.tenant_id:
                    continue
                for kb in kbs:
                    if str(kb.id) == str(kb_id):
                        return kb
            return None

    async def _fake_pipeline_query(self, *, query, agent_id, kb_id, user_id=None, top_k=15, max_depth=2, analysis=None, query_embedding_tuple=None):
        chunk = RetrievedChunk(
            chunk_id=str(uuid.uuid4()),
            text="Quarterly notice period is 30 days.",
            kb_id=str(kb_id[0] if isinstance(kb_id, list) else kb_id),
            position=0,
            embedding_similarity=0.92,
            graph_score=0.9,
            hybrid_score=0.91,
            reason="Seed",
            source="policy.pdf",
        )
        return RAGContext(
            query=query,
            chunks=[chunk],
            entity_mentions={"Policy": [chunk.chunk_id]},
            total_tokens=24,
            search_type="VECTOR",
        )

    monkeypatch.setattr("app.modules.agents.repository.AgentRepository", _FakeAgentRepo)
    monkeypatch.setattr("app.modules.chats.repository.ChatRepository", _FakeChatRepo)
    monkeypatch.setattr("app.modules.knowledge_bases.repository.KnowledgeBaseRepository", _FakeKBRepo)
    monkeypatch.setattr("app.modules.rag.service.AgentRepository", _FakeAgentRepo)
    monkeypatch.setattr("app.modules.rag.service.KnowledgeBaseRepository", _FakeKBRepo)
    monkeypatch.setattr(
        "app.modules.database_knowledgebase.structured_records.hybrid_orchestrator.AgentSourceInventory.list_agent_db_kbs",
        AsyncMock(return_value=[]),
    )
    monkeypatch.setattr(
        "app.modules.database_knowledgebase.structured_records.hybrid_orchestrator.AgentSourceInventory.has_structured_sources",
        AsyncMock(return_value=False),
    )
    monkeypatch.setattr(RAGPipeline, "query", _fake_pipeline_query)
    return app, fake_db, created_sessions


@pytest.mark.asyncio
async def test_17_rest_rag_query_session_lifecycle_and_fail_closed_security(monkeypatch):
    wire, ctxs, llm_http_client = _install_mock_gateway(monkeypatch)
    try:
        from app.modules.rag import service as rag_service_mod

        rag_service_mod._rag_cache.clear()
        rag_service_mod._CACHE_INSERTION_ORDER.clear()

        tenant_id = str(uuid.uuid4())
        other_tenant_id = str(uuid.uuid4())
        user_id = str(uuid.uuid4())
        other_user_id = str(uuid.uuid4())
        other_tenant_user_id = str(uuid.uuid4())
        agent_id = str(uuid.uuid4())
        other_agent_id = str(uuid.uuid4())
        kb_id = uuid.uuid4()

        agent_obj = SimpleNamespace(
            id=uuid.UUID(agent_id),
            tenant_id=uuid.UUID(tenant_id),
            user_id=uuid.UUID(user_id),
            name="Policy Assistant",
            personality="Helpful",
            personality_id=None,
            system_prompt="Answer concisely.",
            agent_type="platform",
            is_active=True,
        )
        kb_obj = SimpleNamespace(
            id=kb_id,
            tenant_id=uuid.UUID(tenant_id),
            agent_id=uuid.UUID(agent_id),
            user_id=uuid.UUID(user_id),
            name="Policy KB",
            description="document",
            source="upload",
            total_chunks=1,
            is_active=True,
        )

        authorized_session_id = str(uuid.uuid4())
        other_user_session_id = str(uuid.uuid4())
        other_agent_session_id = str(uuid.uuid4())
        sessions_by_id = {
            authorized_session_id: SimpleNamespace(
                id=uuid.UUID(authorized_session_id),
                tenant_id=uuid.UUID(tenant_id),
                user_id=uuid.UUID(user_id),
                agent_id=uuid.UUID(agent_id),
                title="Existing Session",
                is_active=True,
            ),
            other_user_session_id: SimpleNamespace(
                id=uuid.UUID(other_user_session_id),
                tenant_id=uuid.UUID(tenant_id),
                user_id=uuid.UUID(other_user_id),
                agent_id=uuid.UUID(agent_id),
                title="Other User Session",
                is_active=True,
            ),
            other_agent_session_id: SimpleNamespace(
                id=uuid.UUID(other_agent_session_id),
                tenant_id=uuid.UUID(tenant_id),
                user_id=uuid.UUID(user_id),
                agent_id=uuid.UUID(other_agent_id),
                title="Other Agent Session",
                is_active=True,
            ),
        }

        app, fake_db, created_sessions = _build_rest_rag_test_app(
            monkeypatch,
            agents_by_key={(tenant_id, agent_id): agent_obj},
            kbs_by_agent={(tenant_id, agent_id): [kb_obj]},
            sessions_by_id=sessions_by_id,
        )

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as api_client:
            # 1. Missing session_id -> creates persisted session, reaches DeepInfra, returns persisted session_id
            req1 = f"req-create-{uuid.uuid4().hex[:8]}"
            r1 = await api_client.post(
                f"/api/v1/rag/{agent_id}/query",
                json={"query": "What is the notice period policy?", "Memory": "False"},
                headers={
                    "X-Test-Tenant-ID": tenant_id,
                    "X-Test-User-ID": user_id,
                    "X-Test-Request-ID": req1,
                },
            )
            assert r1.status_code == 200, r1.text
            body1 = r1.json()
            assert len(created_sessions) == 1
            persisted_sid = str(created_sessions[0].id)
            assert body1["session_id"] == persisted_sid
            assert "Verified answer." in body1["answer"]
            assert fake_db.commit.await_count >= 1
            assert len(wire) == 1
            assert ctxs[-1].tenant_id == tenant_id
            assert ctxs[-1].user_id == user_id
            assert ctxs[-1].agent_id == agent_id
            assert ctxs[-1].session_id == persisted_sid
            assert ctxs[-1].request_id == req1
            assert ctxs[-1].source_module == "rag_routes"

            # 2. Existing authorized session_id -> reuses session (no new session), reaches DeepInfra, returns session_id
            req2 = f"req-reuse-{uuid.uuid4().hex[:8]}"
            rag_service_mod._rag_cache.clear()
            rag_service_mod._CACHE_INSERTION_ORDER.clear()
            r2 = await api_client.post(
                f"/api/v1/rag/{agent_id}/query",
                json={
                    "query": "Explain the 30 day notice clause in detail",
                    "session_id": authorized_session_id,
                    "Memory": "False",
                },
                headers={
                    "X-Test-Tenant-ID": tenant_id,
                    "X-Test-User-ID": user_id,
                    "X-Test-Request-ID": req2,
                },
            )
            assert r2.status_code == 200, r2.text
            body2 = r2.json()
            assert len(created_sessions) == 1  # No extra session created
            assert body2["session_id"] == authorized_session_id
            assert len(wire) == 2
            assert ctxs[-1].session_id == authorized_session_id
            assert ctxs[-1].request_id == req2

            wire_count_before_rejects = len(wire)

            # 3a. Session belonging to another user -> rejected 403 before provider dispatch
            r3 = await api_client.post(
                f"/api/v1/rag/{agent_id}/query",
                json={
                    "query": "What is the notice period policy?",
                    "session_id": other_user_session_id,
                    "Memory": "False",
                },
                headers={
                    "X-Test-Tenant-ID": tenant_id,
                    "X-Test-User-ID": user_id,
                    "X-Test-Request-ID": "req-cross-user",
                },
            )
            assert r3.status_code == 403

            # 3b. Session belonging to another agent -> rejected 403 before provider dispatch
            r4 = await api_client.post(
                f"/api/v1/rag/{agent_id}/query",
                json={
                    "query": "What is the notice period policy?",
                    "session_id": other_agent_session_id,
                    "Memory": "False",
                },
                headers={
                    "X-Test-Tenant-ID": tenant_id,
                    "X-Test-User-ID": user_id,
                    "X-Test-Request-ID": "req-cross-agent",
                },
            )
            assert r4.status_code == 403

            # 3c. Cross-tenant / nonexistent agent -> rejected 404 before provider dispatch
            r5 = await api_client.post(
                f"/api/v1/rag/{agent_id}/query",
                json={"query": "What is the notice period policy?", "Memory": "False"},
                headers={
                    "X-Test-Tenant-ID": other_tenant_id,
                    "X-Test-User-ID": user_id,
                    "X-Test-Request-ID": "req-cross-tenant",
                },
            )
            assert r5.status_code == 404

            # 4a. Missing authenticated user -> rejected 401 before provider dispatch
            r6 = await api_client.post(
                f"/api/v1/rag/{agent_id}/query",
                json={"query": "What is the notice period policy?", "Memory": "False"},
                headers={
                    "X-Test-Tenant-ID": tenant_id,
                    "X-Test-Request-ID": "req-no-user",
                },
            )
            assert r6.status_code == 401

            # 4b. Missing authenticated tenant -> rejected 401 before provider dispatch
            r7 = await api_client.post(
                f"/api/v1/rag/{agent_id}/query",
                json={"query": "What is the notice period policy?", "Memory": "False"},
                headers={
                    "X-Test-User-ID": user_id,
                    "X-Test-Request-ID": "req-no-tenant",
                },
            )
            assert r7.status_code == 401

            # 4c. Missing request_id -> rejected 401 before provider dispatch
            r8 = await api_client.post(
                f"/api/v1/rag/{agent_id}/query",
                json={"query": "What is the notice period policy?", "Memory": "False"},
                headers={
                    "X-Test-Tenant-ID": tenant_id,
                    "X-Test-User-ID": user_id,
                },
            )
            assert r8.status_code == 401

            # 5. Every rejected case resulted in ZERO provider wire requests & no extra created sessions
            assert len(wire) == wire_count_before_rejects
            assert len(created_sessions) == 1
            assert get_active_privacy_context() is None
    finally:
        await llm_http_client.aclose()


def _build_local_sample_pdf(text: str) -> bytes:
    """Build a minimal 1-page valid PDF in memory for Instant PDF upload tests."""
    import io as _io

    safe = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    stream_data = f"BT /F1 12 Tf 50 750 Td 16 TL ({safe}) Tj T* ET".encode("latin-1", errors="replace")
    all_objs = [
        (1, b"<< /Type /Catalog /Pages 2 0 R >>"),
        (2, b"<< /Type /Pages /Kids [4 0 R] /Count 1 >>"),
        (3, f"<< /Length {len(stream_data)} >>\nstream\n".encode("ascii") + stream_data + b"\nendstream"),
        (
            4,
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> >> >> "
            b"/Contents 3 0 R >>",
        ),
    ]
    buf = _io.BytesIO()
    buf.write(b"%PDF-1.4\n")
    offsets = {}
    for num, body in all_objs:
        offsets[num] = buf.tell()
        buf.write(f"{num} 0 obj\n".encode("ascii"))
        buf.write(body)
        buf.write(b"\nendobj\n")
    xref_pos = buf.tell()
    buf.write(f"xref\n0 {len(all_objs) + 1}\n0000000000 65535 f \n".encode("ascii"))
    for num in range(1, len(all_objs) + 1):
        buf.write(f"{offsets[num]:010d} 00000 n \n".encode("ascii"))
    buf.write(f"trailer\n<< /Size {len(all_objs) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF".encode("ascii"))
    return buf.getvalue()


@pytest.mark.asyncio
async def test_18_instant_pdf_upload_identity_and_e2e_embedding_qa(monkeypatch):
    wire, ctxs, llm_http_client = _install_mock_gateway(monkeypatch)
    try:
        from fastapi import FastAPI
        from app.core.database import get_db
        from app.modules.instant_pdf import orchestrator as orch_mod
        from app.modules.instant_pdf import routes as instant_routes
        from app.modules.instant_pdf.config import InstantPDFConfig, PrivacyPolicyConfig
        from app.modules.instant_pdf.context.context_manager import ContextManager
        from app.modules.instant_pdf.orchestrator import InstantPDFOrchestrator
        from app.modules.instant_pdf.processing.manager import ProcessingManager
        from app.modules.instant_pdf.schemas import DocumentStatus

        tenant_id = str(uuid.uuid4())
        other_tenant_id = str(uuid.uuid4())
        owner_user_id = str(uuid.uuid4())
        other_user_id = str(uuid.uuid4())
        inactive_user_id = str(uuid.uuid4())
        missing_db_user_id = str(uuid.uuid4())
        other_tenant_user_id = str(uuid.uuid4())
        agent_id = str(uuid.uuid4())
        ghost_owner_agent_id = str(uuid.uuid4())
        session_id = str(uuid.uuid4())
        other_user_session_id = str(uuid.uuid4())

        agents_by_key = {
            (tenant_id, agent_id): SimpleNamespace(
                id=uuid.UUID(agent_id),
                tenant_id=uuid.UUID(tenant_id),
                user_id=uuid.UUID(owner_user_id),
                is_active=True,
            ),
            (tenant_id, ghost_owner_agent_id): SimpleNamespace(
                id=uuid.UUID(ghost_owner_agent_id),
                tenant_id=uuid.UUID(tenant_id),
                user_id=uuid.UUID(missing_db_user_id),
                is_active=True,
            ),
        }
        users_by_id = {
            owner_user_id: SimpleNamespace(
                id=uuid.UUID(owner_user_id),
                tenant_id=uuid.UUID(tenant_id),
                is_active=True,
                is_admin=False,
                role="member",
            ),
            other_user_id: SimpleNamespace(
                id=uuid.UUID(other_user_id),
                tenant_id=uuid.UUID(tenant_id),
                is_active=True,
                is_admin=False,
                role="member",
            ),
            inactive_user_id: SimpleNamespace(
                id=uuid.UUID(inactive_user_id),
                tenant_id=uuid.UUID(tenant_id),
                is_active=False,
                is_admin=False,
                role="member",
            ),
            other_tenant_user_id: SimpleNamespace(
                id=uuid.UUID(other_tenant_user_id),
                tenant_id=uuid.UUID(other_tenant_id),
                is_active=True,
                is_admin=False,
                role="member",
            ),
        }
        sessions_by_id = {
            session_id: SimpleNamespace(
                id=uuid.UUID(session_id),
                tenant_id=uuid.UUID(tenant_id),
                user_id=uuid.UUID(owner_user_id),
                agent_id=uuid.UUID(agent_id),
                is_active=True,
            ),
            other_user_session_id: SimpleNamespace(
                id=uuid.UUID(other_user_session_id),
                tenant_id=uuid.UUID(tenant_id),
                user_id=uuid.UUID(other_user_id),
                agent_id=uuid.UUID(agent_id),
                is_active=True,
            ),
        }

        class _FakeAgentRepo:
            def __init__(self, _db, tid: str) -> None:
                self.tid = str(tid)

            async def get_by_id(self, aid: str, user_id: Optional[str] = None):
                ag = agents_by_key.get((self.tid, str(aid)))
                if ag is None:
                    return None
                if user_id and str(ag.user_id) != str(user_id):
                    return None
                return ag

        class _FakeChatRepo:
            def __init__(self, _db, tid: str) -> None:
                self.tid = str(tid)

            async def get_session_by_id(self, sid: str):
                sess = sessions_by_id.get(str(sid))
                if sess is None or str(sess.tenant_id) != self.tid:
                    return None
                return sess

        fake_db = MagicMock()
        fake_db.get = AsyncMock(side_effect=lambda _model, uid: users_by_id.get(str(uid)))
        fake_db.commit = AsyncMock(return_value=None)
        fake_db.rollback = AsyncMock(return_value=None)

        async def _override_get_db():
            yield fake_db

        cfg = InstantPDFConfig(
            enable_ephemeral_disk_cache=False,
            privacy=PrivacyPolicyConfig(
                strict_local_only=False,
                allow_external_embeddings=True,
                allow_external_reranking=False,
            ),
        )
        ctx_mgr = ContextManager(cfg, temp_store=None)
        proc_mgr = ProcessingManager(ctx_mgr, cfg)
        orch = InstantPDFOrchestrator(cfg, ctx_mgr, proc_mgr)

        from app.modules.instant_pdf.integration import conversation_adapter as conv_adapter_mod

        monkeypatch.setattr("app.modules.agents.repository.AgentRepository", _FakeAgentRepo)
        monkeypatch.setattr("app.modules.chats.repository.ChatRepository", _FakeChatRepo)
        monkeypatch.setattr(instant_routes, "get_instant_pdf_orchestrator", lambda: orch)
        monkeypatch.setattr(orch_mod, "get_instant_pdf_orchestrator", lambda: orch)
        monkeypatch.setattr(conv_adapter_mod, "get_instant_pdf_orchestrator", lambda: orch)

        app = FastAPI()

        @app.middleware("http")
        async def _auth_mw(request, call_next):
            # Mirror TenantContextMiddleware: populates tenant_id, user_id, and request_id only.
            if "X-Test-Tenant-ID" in request.headers:
                request.state.tenant_id = request.headers["X-Test-Tenant-ID"]
            if "X-Test-User-ID" in request.headers:
                request.state.user_id = request.headers["X-Test-User-ID"]
            if "X-Test-Request-ID" in request.headers:
                request.state.request_id = request.headers["X-Test-Request-ID"]
            return await call_next(request)

        app.dependency_overrides[get_db] = _override_get_db
        app.include_router(instant_routes.router)

        pdf_one = _build_local_sample_pdf("Employee Benefit Cap is 75000 INR annually.")
        pdf_two = _build_local_sample_pdf("Travel Reimbursement Limit is 18000 INR per quarter.")

        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://testserver",
            ) as client:
                # 1. Valid authenticated agent + session_id -> 202, real identity persisted, embedding & QA use it
                r_ok = await client.post(
                    "/api/v1/instant-pdf/upload",
                    data={"agent_id": agent_id, "session_id": session_id},
                    files={"file": ("benefits.pdf", pdf_one, "application/pdf")},
                    headers={
                        "X-Test-Tenant-ID": tenant_id,
                        "X-Test-User-ID": owner_user_id,
                        "X-Test-Request-ID": "req-up-1",
                    },
                )
                assert r_ok.status_code == 202, r_ok.text
                b_ok = r_ok.json()
                doc_id_1 = b_ok["doc_id"]
                assert b_ok["agent_id"] == agent_id
                assert b_ok["session_id"] == session_id

                # Wait for async ProcessingManager embedding job to finish cleanly
                for _ in range(60):
                    stored_ctx = await ctx_mgr.get_context(doc_id_1, tenant_id, owner_user_id)
                    if stored_ctx.status == DocumentStatus.READY:
                        break
                    await asyncio.sleep(0.05)
                assert stored_ctx.status == DocumentStatus.READY
                assert stored_ctx.tenant_id == tenant_id
                assert stored_ctx.user_id == owner_user_id
                assert stored_ctx.session_id == session_id
                assert stored_ctx.agent_id == agent_id
                assert stored_ctx.has_embeddings is True

                # Verify background ingestion embedding call used exact verified ownership
                assert len(wire) >= 1
                assert ctxs[-1].tenant_id == tenant_id
                assert ctxs[-1].user_id == owner_user_id
                assert ctxs[-1].session_id == session_id
                assert ctxs[-1].agent_id == agent_id
                assert ctxs[-1].source_module == "instant_pdf_ingestion"

                # Subsequent QA retrieval + streaming answer via ConversationPDFAdapter/QAEngine preserves real identity
                from app.modules.instant_pdf.integration.conversation_adapter import ConversationPDFAdapter

                turn_req_id = f"turn-{uuid.uuid4().hex[:8]}"
                qa_ctx_txt, qa_cits, _, _ = await orch.retrieve_evidence(
                    query="Benefit Cap",
                    tenant_id=tenant_id,
                    user_id=owner_user_id,
                    session_id=session_id,
                    doc_ids=[doc_id_1],
                    agent_id=agent_id,
                    request_id=turn_req_id,
                )
                assert "75000 INR" in qa_ctx_txt
                assert len(qa_cits) >= 1
                assert ctxs[-1].tenant_id == tenant_id
                assert ctxs[-1].user_id == owner_user_id
                assert ctxs[-1].session_id == session_id
                assert ctxs[-1].agent_id == agent_id
                assert ctxs[-1].request_id == turn_req_id
                assert ctxs[-1].purpose == "instant_pdf_query_embedding"

                tokens_out: List[str] = []
                stream_res = await ConversationPDFAdapter.stream_turn(
                    query="What is the Benefit Cap?",
                    tenant_id=tenant_id,
                    user_id=owner_user_id,
                    session_id=session_id,
                    ephemeral_doc_ids=[doc_id_1],
                    chat_history=None,
                    on_token=lambda tok: asyncio.sleep(0, result=tokens_out.append(tok)),
                    on_sources=lambda _s: asyncio.sleep(0),
                    on_error=lambda err: pytest.fail(f"Unexpected stream error: {err}"),
                    agent_id=agent_id,
                    enable_observability=False,
                    request_id=turn_req_id,
                )
                assert stream_res.error is None
                assert "Hello grounded." in stream_res.full_text
                assert ctxs[-1].agent_id == agent_id
                assert ctxs[-1].request_id == turn_req_id
                assert ctxs[-1].purpose == "instant_pdf_stream_answer"

                # 2. Explicit form agent_id with omitted session_id generates full 32-hex ephem_sess_ UUID
                r_no_sess = await client.post(
                    "/api/v1/instant-pdf/upload",
                    data={"agent_id": agent_id},
                    files={"file": ("travel.pdf", pdf_two, "application/pdf")},
                    headers={
                        "X-Test-Tenant-ID": tenant_id,
                        "X-Test-User-ID": owner_user_id,
                        "X-Test-Request-ID": "req-up-2",
                    },
                )
                assert r_no_sess.status_code == 202, r_no_sess.text
                b_no_sess = r_no_sess.json()
                doc_id_2 = b_no_sess["doc_id"]
                generated_sess = b_no_sess["session_id"]
                assert re.fullmatch(r"ephem_sess_[0-9a-f]{32}", generated_sess), generated_sess
                assert b_no_sess["agent_id"] == agent_id
                for _ in range(60):
                    stored_ctx_2 = await ctx_mgr.get_context(doc_id_2, tenant_id, owner_user_id)
                    if stored_ctx_2.status == DocumentStatus.READY:
                        break
                    await asyncio.sleep(0.05)
                assert stored_ctx_2.status == DocumentStatus.READY
                assert stored_ctx_2.agent_id == agent_id
                assert stored_ctx_2.session_id == generated_sess
                assert ctxs[-1].agent_id == agent_id
                assert ctxs[-1].session_id == generated_sess

                wire_before_rejects = len(wire)
                docs_before_rejects = len(ctx_mgr._docs)

                # 3a. Missing explicit form agent_id -> 400
                r_no_agent = await client.post(
                    "/api/v1/instant-pdf/upload",
                    files={"file": ("no_agent.pdf", pdf_one, "application/pdf")},
                    headers={"X-Test-Tenant-ID": tenant_id, "X-Test-User-ID": owner_user_id},
                )
                assert r_no_agent.status_code == 400

                # 3b. Sentinel/placeholder agent_id ("default", "unknown", "system", zero-UUID) -> 400
                for bad_agent in ("default", "unknown", "system", "00000000-0000-0000-0000-000000000000"):
                    r_bad = await client.post(
                        "/api/v1/instant-pdf/upload",
                        data={"agent_id": bad_agent},
                        files={"file": ("bad_agent.pdf", pdf_one, "application/pdf")},
                        headers={"X-Test-Tenant-ID": tenant_id, "X-Test-User-ID": owner_user_id},
                    )
                    assert r_bad.status_code == 400

                # 4a. Missing DB User record MUST fail closed BEFORE agent ownership evaluation -> 401
                r_missing_user = await client.post(
                    "/api/v1/instant-pdf/upload",
                    data={"agent_id": ghost_owner_agent_id},
                    files={"file": ("ghost.pdf", pdf_one, "application/pdf")},
                    headers={"X-Test-Tenant-ID": tenant_id, "X-Test-User-ID": missing_db_user_id},
                )
                assert r_missing_user.status_code == 401

                # 4b. Inactive DB User record -> 403
                r_inactive_user = await client.post(
                    "/api/v1/instant-pdf/upload",
                    data={"agent_id": agent_id},
                    files={"file": ("inactive.pdf", pdf_one, "application/pdf")},
                    headers={"X-Test-Tenant-ID": tenant_id, "X-Test-User-ID": inactive_user_id},
                )
                assert r_inactive_user.status_code == 403

                # 4c. Cross-tenant user uploading to tenant_a's agent -> 404; mismatched user-tenant claim -> 403
                r_cross_tenant = await client.post(
                    "/api/v1/instant-pdf/upload",
                    data={"agent_id": agent_id},
                    files={"file": ("cross_tenant.pdf", pdf_one, "application/pdf")},
                    headers={"X-Test-Tenant-ID": other_tenant_id, "X-Test-User-ID": other_tenant_user_id},
                )
                assert r_cross_tenant.status_code == 404

                r_bad_user_tenant = await client.post(
                    "/api/v1/instant-pdf/upload",
                    data={"agent_id": agent_id},
                    files={"file": ("bad_tenant.pdf", pdf_one, "application/pdf")},
                    headers={"X-Test-Tenant-ID": other_tenant_id, "X-Test-User-ID": owner_user_id},
                )
                assert r_bad_user_tenant.status_code == 403

                # 4d. Unauthorized user (same tenant, does not own agent) -> 403
                r_unauth_user = await client.post(
                    "/api/v1/instant-pdf/upload",
                    data={"agent_id": agent_id},
                    files={"file": ("unauth_user.pdf", pdf_one, "application/pdf")},
                    headers={"X-Test-Tenant-ID": tenant_id, "X-Test-User-ID": other_user_id},
                )
                assert r_unauth_user.status_code == 403

                # 4e. Unauthorized session_id (belongs to another user) -> 403
                r_unauth_sess = await client.post(
                    "/api/v1/instant-pdf/upload",
                    data={"agent_id": agent_id, "session_id": other_user_session_id},
                    files={"file": ("unauth_sess.pdf", pdf_one, "application/pdf")},
                    headers={"X-Test-Tenant-ID": tenant_id, "X-Test-User-ID": owner_user_id},
                )
                assert r_unauth_sess.status_code == 403

                # 5. Rejected uploads perform ZERO DeepInfra calls and create ZERO contexts
                assert len(wire) == wire_before_rejects
                assert len(ctx_mgr._docs) == docs_before_rejects

                # Orchestrator direct call with omitted/"default" agent also fails closed before upload handling
                from fastapi import UploadFile
                import io as _io
                from app.modules.instant_pdf.exceptions import InstantPDFError

                with pytest.raises(InstantPDFError) as exc_info:
                    await orch.upload_and_process(
                        UploadFile(filename="x.pdf", file=_io.BytesIO(pdf_one)),
                        tenant_id=tenant_id,
                        user_id=owner_user_id,
                        session_id=session_id,
                        agent_id=None,
                    )
                assert exc_info.value.code == "invalid_identity_context"
                assert len(wire) == wire_before_rejects
        finally:
            await proc_mgr.shutdown()
    finally:
        await llm_http_client.aclose()


@pytest.mark.asyncio
async def test_19_ephemeral_context_mandatory_agent_id_and_delete_validation(monkeypatch):
    from fastapi import FastAPI
    from app.modules.instant_pdf import routes as instant_routes
    from app.modules.instant_pdf.config import InstantPDFConfig, PrivacyPolicyConfig
    from app.modules.instant_pdf.context.context_manager import ContextManager
    from app.modules.instant_pdf.context.lifecycle import EphemeralDocumentContext
    from app.modules.instant_pdf.exceptions import InstantPDFError
    from app.modules.instant_pdf.orchestrator import InstantPDFOrchestrator

    # 1. Direct construction of EphemeralDocumentContext without agent_id must fail
    with pytest.raises(TypeError):
        EphemeralDocumentContext(
            doc_id="doc-missing-agent",
            tenant_id=str(uuid.uuid4()),
            user_id=str(uuid.uuid4()),
            session_id=str(uuid.uuid4()),
            filename="sample.pdf",
            file_size_bytes=128,
            page_count=1,
        )

    cfg = InstantPDFConfig(
        enable_ephemeral_disk_cache=False,
        privacy=PrivacyPolicyConfig(strict_local_only=False),
    )
    ctx_mgr = ContextManager(cfg, temp_store=None)
    orch = InstantPDFOrchestrator(cfg, ctx_mgr)
    tenant_id = str(uuid.uuid4())
    user_id = str(uuid.uuid4())
    agent_id = str(uuid.uuid4())
    session_id = str(uuid.uuid4())

    doc_ctx = await ctx_mgr.create_context(
        doc_id=f"doc-{uuid.uuid4().hex}",
        tenant_id=tenant_id,
        user_id=user_id,
        session_id=session_id,
        filename="valid.pdf",
        file_size_bytes=128,
        page_count=1,
        agent_id=agent_id,
    )
    assert doc_ctx.agent_id == agent_id

    # 2. ContextManager.delete_agent_documents must reject empty/sentinel agent identities
    for invalid_agent in (None, "", "   ", "default", "unknown", "system", "00000000-0000-0000-0000-000000000000"):
        with pytest.raises(InstantPDFError) as exc_info:
            await ctx_mgr.delete_agent_documents(tenant_id, user_id, invalid_agent)  # type: ignore[arg-type]
        assert exc_info.value.code == "invalid_identity_context"

    # Valid agent document remains intact
    assert len(await ctx_mgr.list_agent_documents(tenant_id, user_id, agent_id)) == 1

    # 3. REST DELETE /agent/{agent_id} with sentinel "default" fails closed with HTTP 400
    monkeypatch.setattr(instant_routes, "get_instant_pdf_orchestrator", lambda: orch)
    app = FastAPI()

    @app.middleware("http")
    async def _auth_mw(request, call_next):
        request.state.tenant_id = tenant_id
        request.state.user_id = user_id
        return await call_next(request)

    app.include_router(instant_routes.router)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        r_del_default = await client.delete("/api/v1/instant-pdf/agent/default")
        assert r_del_default.status_code == 400

    # 4. Valid agent deletion succeeds and removes the document
    removed = await ctx_mgr.delete_agent_documents(tenant_id, user_id, agent_id)
    assert removed == 1
    assert len(await ctx_mgr.list_agent_documents(tenant_id, user_id, agent_id)) == 0
