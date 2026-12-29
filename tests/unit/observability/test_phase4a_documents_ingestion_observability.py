"""Focused observability tests for Phase 4A: Documents & Ingestion Pipelines."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
import sys
import types
from typing import Optional
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from opentelemetry.sdk.trace.export import SpanExporter, SpanExportResult

from app.core.embeddings import EmbeddingGenerator
from app.core.graph_cleanup import GraphCleanupService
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
    inject_traceparent,
    reset_langfuse_config_cache,
    start_trace,
    trace_scope,
)
from app.core.pdf_extractor import PDFExtractor
from app.core.unified_extractor import UnifiedExtractor
from app.modules.knowledge_bases.kb_summary import generate_kb_summary_embedding
from app.modules.knowledge_bases.service import KnowledgeBaseService
from app.modules.knowledge_bases.services.excel_ingestion_service import ExcelIngestionService
from app.modules.knowledge_bases.services.esdip.domain.business_object import (
    BusinessObject,
    ObjectState,
)
from app.modules.knowledge_bases.services.esdip.domain.provenance import Provenance
from app.modules.ontology import schemas as ont_schemas
from app.modules.ontology.service import OntologyService
from app.modules.privacy_gateway import PrivacyGateway, PrivacyGatewayConfig
from app.modules.tripets.extractor import TripletExtractor
from app.modules.tripets.standard_writer import StandardTripletWriter
from app.worker.jobs import embedding as emb_job_mod
from app.worker.jobs import graph_update as graph_job_mod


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
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-lf-phase4a-test-secret")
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
    mgr = get_langfuse_manager()
    mgr.flush()


def _span_attrs(span) -> dict:
    return dict(getattr(span, "attributes", {}) or {})


def _all_span_strings(spans) -> str:
    chunks = []
    for sp in spans:
        chunks.append(sp.name)
        for k, v in _span_attrs(sp).items():
            chunks.append(f"{k}={v}")
    return "\n".join(chunks)


class _StubGatewayAdapter(ProviderAdapter):
    supported_operations = frozenset(AIOperationType)
    requires_output_receipt = False

    def __init__(self, *, text_json: Optional[str] = None) -> None:
        super().__init__("deepinfra")
        self._text_json = text_json or json.dumps(
            {
                "schema_version": "1.0",
                "entities": [{"text": "Acme Corp", "type": "ORGANIZATION", "confidence": 0.95}],
                "triplets": [],
                "events": [],
                "identifiers": [],
                "sections": [],
            }
        )
        self.text_calls = 0
        self.emb_calls = 0
        self.vision_calls = 0

    async def _generate_text(self, payload) -> AdapterTextResult:
        self.text_calls += 1
        return AdapterTextResult(
            content=self._text_json,
            usage=UsageMetadata(prompt_tokens=20, completion_tokens=10, total_tokens=30),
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
            content=self._text_json,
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
                prompt_tokens=12 * len(payload.texts),
                completion_tokens=0,
                total_tokens=12 * len(payload.texts),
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
        self.vision_calls += 1
        return AdapterVisionOCRResult(
            extracted_text=f"OCR_TEXT_SECRET_SHOULD_NOT_LEAK page call {self.vision_calls}",
            usage=UsageMetadata(prompt_tokens=30, completion_tokens=15, total_tokens=45),
            metadata=ProviderResponseMetadata(
                provider_id="deepinfra",
                model_id=payload.target.model_id,
                requested_model_id=payload.target.model_id,
                operation=AIOperationType.VISION_OCR,
                finish_reason="stop",
                attempts=1,
            ),
        )


def _install_stub_gateway(monkeypatch, *, text_json: Optional[str] = None) -> _StubGatewayAdapter:
    from app.core.llm.gateway.image_auth import sign_image_transmission_authorization

    class _NoopImageAuth:
        def __init__(self, signing_key: bytes) -> None:
            self._signing_key = signing_key

        async def authorize_image_transmission(self, req):
            return sign_image_transmission_authorization(req, signing_key=self._signing_key, decision="approved")

    adapter = _StubGatewayAdapter(text_json=text_json)
    registry = ProviderRegistry()
    registry.register(adapter)
    img_key = b"phase4a-test-image-auth-key-32bytes"
    gw = UniversalAIGatewayClient(
        registry=registry,
        privacy_gateway=PrivacyGateway(PrivacyGatewayConfig(enable_presidio=False)),
        image_authorizer=_NoopImageAuth(img_key),
        image_auth_key=img_key,
    )
    import app.core.llm.deepinfra_runtime as rt_mod
    import app.core.embeddings as emb_mod

    monkeypatch.setattr(rt_mod, "get_deepinfra_gateway_client", lambda: gw)
    emb_mod._deepinfra_client = None
    monkeypatch.setattr(emb_mod.settings, "use_real_embeddings", True)
    return adapter


@pytest.mark.asyncio
async def test_kb_ingest_document_aggregates_chunks_and_omits_raw_document_text(monkeypatch):
    exporter = _enable_langfuse(monkeypatch, pub_key="pk-lf-phase4a-ingest-agg", trace_chunks=False)
    adapter = _install_stub_gateway(monkeypatch)

    kb_id = uuid.uuid4()
    tenant_id = uuid.uuid4()
    user_id = uuid.uuid4()
    agent_id = uuid.uuid4()

    kb_obj = types.SimpleNamespace(
        id=kb_id,
        tenant_id=tenant_id,
        user_id=user_id,
        agent_id=agent_id,
        name="Confidential Compliance Manual",
        source="user_upload",
        dataset_schema=None,
        metadata_json={},
        s3_path=None,
        parsed_path=None,
    )

    db = MagicMock()
    db.add = MagicMock()
    db.add_all = MagicMock()
    baseline_res = MagicMock()
    baseline_res.fetchone = MagicMock(return_value=types.SimpleNamespace(doc_count=0, avg_epc=None))
    db.execute = AsyncMock(return_value=baseline_res)
    db.commit = AsyncMock(return_value=None)
    db.rollback = AsyncMock(return_value=None)

    service = KnowledgeBaseService(db, str(tenant_id))
    service.repository = MagicMock()
    service.repository.get_by_id = AsyncMock(return_value=kb_obj)
    service.repository.increment_chunks = AsyncMock(return_value=True)
    service.neo4j_repo = MagicMock()
    service.neo4j_repo.execute_write = AsyncMock(return_value=[])

    # Force real LLM path inside safe_extract_unified for all 3 chunks
    import app.modules.knowledge_bases.service as kb_svc_mod
    from app.core import adaptive_chunker as ac_mod

    secret_token = "RAW_DOC_SECRET_TOKEN_XYZ_998877"
    fake_chunks = [
        {"chunk_text": f"Sentence one with sufficient length to be dense. {secret_token} clause alpha for verification. Another supporting sentence in clause alpha.", "metadata": {"section": "Sec 1"}},
        {"chunk_text": f"Sentence two with sufficient length to be dense. {secret_token} clause beta for verification. Another supporting sentence in clause beta.", "metadata": {"section": "Sec 2"}},
        {"chunk_text": f"Sentence three with sufficient length to be dense. {secret_token} clause gamma for verification. Another supporting sentence in clause gamma.", "metadata": {"section": "Sec 3"}},
    ]
    monkeypatch.setattr(ac_mod.AdaptiveChunker, "chunk", AsyncMock(return_value=fake_chunks))
    monkeypatch.setattr(kb_svc_mod.settings, "use_triplet_extraction", False)

    pgw_ctx = build_trusted_privacy_context(
        request_id="req-ingest-1",
        tenant_id=str(tenant_id),
        user_id=str(user_id),
        session_id=f"ingestion-{kb_id}",
        agent_id=str(agent_id),
        source_module="knowledge_bases",
        purpose="document_ingestion",
    )

    bg_tasks = []
    orig_create_task = asyncio.create_task

    def _capture_task(coro):
        task = orig_create_task(coro)
        bg_tasks.append(task)
        return task

    monkeypatch.setattr(kb_svc_mod.asyncio, "create_task", _capture_task)

    with patch("app.modules.knowledge_bases.tasks.generate_kb_noisy_words", new=AsyncMock(return_value=None)):
        with privacy_request_context(pgw_ctx):
            res = await service.ingest_document(
                str(kb_id),
                f"Full sensitive text containing {secret_token}",
                source="https://example.com/private.pdf?token=sk-leak-query-param",
            )

    if bg_tasks:
        await asyncio.gather(*bg_tasks, return_exceptions=True)

    assert res["success"] is True
    assert res["data"]["chunks_created"] == 3
    assert adapter.emb_calls == 1
    assert adapter.text_calls == 3

    _flush()
    spans = exporter.get_finished_spans()
    names = [s.name for s in spans]
    assert "kb_document_ingestion" in names
    assert "kb_chunking" in names
    assert "kb_chunk_embeddings" in names
    assert "kb_unified_extraction" in names
    assert "kb_background_neo4j_sync" in names
    # Default trace_ingestion_chunks=False: NO per-chunk child spans or per-chunk gateway spans!
    assert "chunk_unified_extraction" not in names
    assert "gateway_text_generation_with_usage" not in names
    assert "gateway_embedding" not in names

    # Usage aggregated onto stage span metadata (serialized into langfuse.observation.metadata.usage_summary)
    ext_spans = [s for s in spans if s.name == "kb_unified_extraction"]
    assert len(ext_spans) == 1
    ext_attrs_map = _span_attrs(ext_spans[0])
    ext_usage_raw = ext_attrs_map.get("langfuse.observation.metadata.usage_summary")
    assert ext_usage_raw is not None
    ext_usage = json.loads(ext_usage_raw) if isinstance(ext_usage_raw, str) else ext_usage_raw
    assert ext_usage["gateway_calls"] == 3
    assert ext_usage["usage_unit"] == "tokens"
    assert ext_usage["input_usage_count"] == 60
    assert ext_usage["output_usage_count"] == 30
    assert ext_usage["total_usage_count"] == 90
    assert "REDACTED" not in json.dumps(ext_usage)
    assert ext_usage["total_cost_usd"] > 0
    assert ext_usage["error_count"] == 0
    assert ext_usage["models_used"]

    emb_spans = [s for s in spans if s.name == "kb_chunk_embeddings"]
    assert len(emb_spans) == 1
    emb_attrs_map = _span_attrs(emb_spans[0])
    emb_usage_raw = emb_attrs_map.get("langfuse.observation.metadata.usage_summary")
    assert emb_usage_raw is not None
    emb_usage = json.loads(emb_usage_raw) if isinstance(emb_usage_raw, str) else emb_usage_raw
    assert emb_usage["gateway_calls"] == 1
    assert emb_usage["usage_unit"] == "tokens"
    assert emb_usage["input_usage_count"] == 36
    assert emb_usage["total_usage_count"] == 36
    assert "REDACTED" not in json.dumps(emb_usage)

    # Also verify root trace usage_summary counts are unredacted across stages
    root_spans = [s for s in spans if s.name == "kb_document_ingestion"]
    assert len(root_spans) == 1
    root_usage_raw = _span_attrs(root_spans[0]).get("langfuse.observation.metadata.usage_summary")
    root_usage = json.loads(root_usage_raw) if isinstance(root_usage_raw, str) else root_usage_raw
    assert root_usage["gateway_calls"] == 4
    assert root_usage["usage_unit"] == "tokens"
    assert root_usage["input_usage_count"] == 96
    assert root_usage["output_usage_count"] == 30
    assert root_usage["total_usage_count"] == 126
    assert "REDACTED" not in json.dumps(root_usage)

    # Zero raw document text or secret query-param leak
    dumped = _all_span_strings(spans)
    assert secret_token not in dumped
    assert "sk-leak-query-param" not in dumped


@pytest.mark.asyncio
async def test_unified_extractor_and_pdf_repair_emit_chunk_spans_only_when_enabled(monkeypatch):
    exporter = _enable_langfuse(monkeypatch, pub_key="pk-lf-phase4a-chunks-on", trace_chunks=True)
    _install_stub_gateway(monkeypatch)

    tenant_id = str(uuid.uuid4())
    pgw_ctx = build_trusted_privacy_context(
        request_id="req-chunks-on",
        tenant_id=tenant_id,
        user_id=str(uuid.uuid4()),
        session_id="sess-chunks-on",
        agent_id=str(uuid.uuid4()),
        source_module="unified_extractor",
        purpose="chunk_extraction",
    )

    tr = start_trace(
        name="test_chunk_debug_trace",
        module="knowledge_bases",
        tenant_id=tenant_id,
        omit_content=True,
    )
    extractor = UnifiedExtractor(tenant_id=tenant_id)
    with trace_scope(tr):
        with privacy_request_context(pgw_ctx):
            await extractor.extract_all("chunk_0", "SENSITIVE_CHUNK_BODY Alpha Corp signed Agreement 1.")
            repaired = await PDFExtractor._repair_markdown_with_llm("# Heading\n\nSENSITIVE_PDF_BODY")
    tr.finish(status="success")
    assert repaired

    _flush()
    names = [s.name for s in exporter.get_finished_spans()]
    assert "chunk_unified_extraction" in names
    assert "pdf_markdown_repair" in names
    assert "pdf_markdown_repair_segment" in names
    assert "gateway_text_generation_with_usage" in names
    assert "gateway_text_generation" in names

    # Native Langfuse usage_details on gateway spans remains authoritative and unredacted
    gw_gen_span = next(s for s in exporter.get_finished_spans() if s.name == "gateway_text_generation_with_usage")
    gw_usage_raw = _span_attrs(gw_gen_span).get("langfuse.observation.usage_details")
    assert gw_usage_raw is not None
    gw_usage = json.loads(gw_usage_raw) if isinstance(gw_usage_raw, str) else gw_usage_raw
    assert gw_usage["input"] == 20
    assert gw_usage["output"] == 10
    assert gw_usage["total"] == 30

    dumped = _all_span_strings(exporter.get_finished_spans())
    assert "SENSITIVE_CHUNK_BODY" not in dumped
    assert "SENSITIVE_PDF_BODY" not in dumped


@pytest.mark.asyncio
async def test_pdf_extractor_vision_ocr_batch_aggregates_without_raw_leak(monkeypatch):
    exporter = _enable_langfuse(monkeypatch, pub_key="pk-lf-phase4a-pdf-vision", trace_chunks=False)
    adapter = _install_stub_gateway(
        monkeypatch,
        text_json="OCR_TEXT_SECRET_SHOULD_NOT_LEAK reconstructed markdown",
    )

    tenant_id = str(uuid.uuid4())
    user_id = str(uuid.uuid4())
    agent_id = str(uuid.uuid4())
    pgw_ctx = build_trusted_privacy_context(
        request_id="req-pdf-vision",
        tenant_id=tenant_id,
        user_id=user_id,
        session_id="sess-pdf-vision",
        agent_id=agent_id,
        source_module="pdf_extractor",
        purpose="vision_ocr",
    )

    monkeypatch.setattr(PDFExtractor, "_extract_gdocz", AsyncMock(return_value=""))

    # Inject fake pdfplumber & pypdfium2 + Docling converter so fallback triggers Vision OCR cleanly
    fake_page = MagicMock()
    fake_page.extract_text = MagicMock(return_value="")
    fake_page.extract_tables = MagicMock(return_value=[])
    fake_pdf_ctx = MagicMock()
    fake_pdf_ctx.__enter__ = MagicMock(return_value=MagicMock(pages=[fake_page, fake_page]))
    fake_pdf_ctx.__exit__ = MagicMock(return_value=None)
    fake_pdfplumber = types.SimpleNamespace(open=MagicMock(return_value=fake_pdf_ctx))

    class _FakePix:
        def to_pil(self):
            class _FakeImg:
                mode = "RGB"

                def save(self, buf, format="JPEG", quality=88):
                    buf.write(b"\xff\xd8\xff\xd9")

            return _FakeImg()

    class _FakePdfDoc:
        def __init__(self, _bytes=b""):
            pass

        @classmethod
        def new(cls):
            return cls(b"")

        def import_pages(self, _doc, _pages):
            pass

        def save(self, path):
            with open(path, "wb") as f:
                f.write(b"%PDF-1.4")

        def __getitem__(self, idx):
            return types.SimpleNamespace(render=lambda scale=2.0: _FakePix())

        def close(self):
            pass

    fake_pypdfium2 = types.SimpleNamespace(PdfDocument=_FakePdfDoc)
    fake_converter = MagicMock()
    fake_converter.convert = MagicMock(side_effect=RuntimeError("Force Vision OCR"))

    import app.core.pdf_extractor as pdf_mod
    from app.core.llm.deepinfra_llm import DeepInfraLLMClient

    orig_vision_ocr = DeepInfraLLMClient.vision_ocr

    async def _opted_in_vision_ocr(self, image_bytes, tenant_id=None, agent_id=None, **kwargs):
        kwargs.setdefault("allow_external_image_transmission", True)
        return await orig_vision_ocr(self, image_bytes, tenant_id=tenant_id, agent_id=agent_id, **kwargs)

    monkeypatch.setattr(DeepInfraLLMClient, "vision_ocr", _opted_in_vision_ocr)
    monkeypatch.setitem(sys.modules, "pdfplumber", fake_pdfplumber)
    monkeypatch.setitem(sys.modules, "pypdfium2", fake_pypdfium2)
    monkeypatch.setattr(pdf_mod, "get_docling_converter", lambda: fake_converter)
    monkeypatch.setattr(pdf_mod.settings, "gdocz_api_key", "fake-gdocz-key")
    monkeypatch.setattr(pdf_mod.settings, "enable_pdf_fallback", True)
    monkeypatch.setattr(
        "app.core.llm.gateway.DocumentEgressGate.assert_external_ocr_allowed",
        MagicMock(return_value=None),
    )

    tr = start_trace(
        name="test_pdf_extract_trace",
        module="pdf_extractor",
        tenant_id=tenant_id,
        user_id=user_id,
        agent_id=agent_id,
        omit_content=True,
    )
    with trace_scope(tr):
        with privacy_request_context(pgw_ctx):
            extracted = await PDFExtractor.extract_pdf(
                b"%PDF-1.4 dummy",
                "scan_secret.pdf",
                tenant_id=tenant_id,
                agent_id=agent_id,
            )
    tr.finish(status="success")

    assert "OCR_TEXT_SECRET_SHOULD_NOT_LEAK" in str(extracted)
    assert adapter.vision_calls == 2

    _flush()
    spans = exporter.get_finished_spans()
    names = [s.name for s in spans]
    assert "pdf_extraction" in names
    assert "pdf_gdocz_ocr" in names
    assert "pdf_pdfplumber_fallback" in names
    assert "pdf_vision_ocr_batch" in names
    assert "pdf_vision_ocr_page" not in names
    assert "gateway_vision_ocr" not in names

    dumped = _all_span_strings(spans)
    assert "OCR_TEXT_SECRET_SHOULD_NOT_LEAK" not in dumped


@pytest.mark.asyncio
async def test_kb_summary_ontology_triplets_esdip_and_cleanup_instrumentation(monkeypatch):
    exporter = _enable_langfuse(monkeypatch, pub_key="pk-lf-phase4a-components", trace_chunks=False)
    _install_stub_gateway(
        monkeypatch,
        text_json=json.dumps(
            {
                "same_entity": True,
                "confidence": 95,
                "canonical_name": "Acme Corp",
                "reason": "Match",
            }
        ),
    )

    tenant_id = uuid.uuid4()
    kb_id = uuid.uuid4()
    kb_obj = types.SimpleNamespace(
        id=kb_id,
        tenant_id=tenant_id,
        user_id=uuid.uuid4(),
        agent_id=uuid.uuid4(),
        name="Board Summary Doc",
        dataset_schema=None,
        summary_embedding=None,
    )
    chunks_res = MagicMock()
    chunks_res.scalars = lambda: MagicMock(all=lambda: ["CONFIDENTIAL_CHUNK_SUMMARY_INPUT"])
    kb_res = MagicMock()
    kb_res.scalar_one_or_none = lambda: kb_obj
    db = MagicMock()
    db.execute = AsyncMock(side_effect=[kb_res, chunks_res])
    db.add = MagicMock()
    db.commit = AsyncMock(return_value=None)
    db.rollback = AsyncMock(return_value=None)

    await generate_kb_summary_embedding(str(kb_id), db)
    assert isinstance(kb_obj.summary_embedding, list)
    assert len(kb_obj.summary_embedding) == 1024
    assert kb_obj.summary_embedding[0] == pytest.approx(0.1)

    # Triplets batch + writer
    pgw_ctx = build_trusted_privacy_context(
        request_id="req-comp-1",
        tenant_id=str(tenant_id),
        user_id=str(uuid.uuid4()),
        session_id="sess-comp-1",
        agent_id=str(uuid.uuid4()),
        source_module="triplets",
        purpose="triplet_extraction",
    )
    with patch("app.modules.ontology.service.OntologyService.get_ontology", AsyncMock(return_value={"classes": [], "relations": [], "rules": []})):
        with patch("app.core.schema_detector.SchemaDetector.discover_schema", AsyncMock(return_value={"classes": [], "relations": []})):
            with privacy_request_context(pgw_ctx):
                t_ext = TripletExtractor(tenant_id=str(tenant_id))
                results = await t_ext.extract_from_chunks_batch(
                    [
                        {"chunk_id": "c1-12345678", "text": "CONFIDENTIAL_TRIPLET_TEXT Acme hired Alice cleanly for long engineering work."},
                        {"chunk_id": "c2-12345678", "text": "CONFIDENTIAL_TRIPLET_TEXT Acme launched Beta clearly for long product work."},
                    ]
                )
                assert len(results) == 2

                # Ontology service ground_type
                ont = OntologyService(str(tenant_id))
                ont.neo4j_repo = MagicMock()
                ont.neo4j_repo.execute_read = AsyncMock(side_effect=[[], [{"name": "ORGANIZATION"}]])
                grounded = await ont.ground_type("Company", privacy_context=pgw_ctx)
                assert grounded == "ORGANIZATION"

                # ESDIP ExcelIngestionService
                excel_svc = ExcelIngestionService(db, str(tenant_id))
                excel_svc.neo4j_repo = MagicMock()
                excel_svc.neo4j_repo.execute_write = AsyncMock(return_value=[])
                with patch(
                    "app.modules.knowledge_bases.services.excel_ingestion_service.PipelineManager.execute",
                    side_effect=lambda ctx: ctx,
                ):
                    with patch(
                        "app.modules.knowledge_bases.services.esdip.persistence.postgres_writer.PostgresWriter.write",
                        AsyncMock(side_effect=lambda ctx: ctx),
                    ):
                        esdip_res = await excel_svc.ingest_file(str(kb_id), b"a,b\n1,2\n", "sensitive.csv")
                        assert esdip_res["success"] is True

                # GraphCleanupService
                gc = GraphCleanupService(tenant_id=str(tenant_id), kb_id=str(kb_id))
                gc.neo4j_repo = MagicMock()
                gc.neo4j_repo.execute_read = AsyncMock(return_value=[])
                gc.normalize_entities = AsyncMock(return_value={"normalized_count": 2})
                n1 = {
                    "_internal_id": 1,
                    "_labels": ["Entity"],
                    "_outgoing": [],
                    "_incoming": [],
                    "display_name": "Acme Inc",
                    "normalized_name": "acme",
                }
                n2 = {
                    "_internal_id": 2,
                    "_labels": ["Entity"],
                    "_outgoing": [],
                    "_incoming": [],
                    "display_name": "Acme Ltd",
                    "normalized_name": "acme ltd",
                }
                gc.find_duplicate_candidates = AsyncMock(return_value=[(n1, n2)])
                gc.calculate_similarity = MagicMock(return_value=88.0)
                gc._calculate_embedding_similarity = MagicMock(return_value=0.8)
                gc.merge_duplicate_nodes = AsyncMock(return_value=True)
                gc.remove_duplicate_relationships = AsyncMock(return_value={"relationships_deduplicated": 0})
                gc.transitive_reduction = AsyncMock(return_value={"relationships_pruned": 0})
                stats = await gc.cleanup_graph()
                assert stats["total_merges"] == 1

    _flush()
    spans = exporter.get_finished_spans()
    names = [s.name for s in spans]
    assert "kb_summary_embedding" in names
    assert "kb_summary_llm_generation" in names
    assert "kb_summary_centroid_embedding" in names
    assert "triplet_extraction_batch" in names
    assert "triplet_extraction_chunks" in names
    assert "triplet_extract_chunk" not in names
    assert "esdip_excel_ingestion" in names
    assert "esdip_engines_pipeline" in names
    assert "esdip_persistence" in names
    assert "graph_cleanup" in names
    assert "graph_cleanup_llm_verification" in names

    dumped = _all_span_strings(spans)
    assert "CONFIDENTIAL_CHUNK_SUMMARY_INPUT" not in dumped
    assert "CONFIDENTIAL_TRIPLET_TEXT" not in dumped


@pytest.mark.asyncio
async def test_arq_embedding_and_graph_jobs_propagate_traceparent_and_respect_bg_flag(monkeypatch):
    exporter = _enable_langfuse(monkeypatch, pub_key="pk-lf-phase4a-arq", trace_bg=True)
    _install_stub_gateway(monkeypatch)

    kb_id = uuid.uuid4()
    tenant_id = uuid.uuid4()
    kb_obj = types.SimpleNamespace(
        id=kb_id,
        tenant_id=tenant_id,
        user_id=uuid.uuid4(),
        agent_id=uuid.uuid4(),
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
    monkeypatch.setattr(emb_job_mod, "AsyncSessionLocal", lambda: db_cm)

    redis = MagicMock()
    redis.enqueue_job = AsyncMock(return_value=None)

    parent_trace = start_trace(
        name="http_trigger_ingestion",
        module="knowledge_bases",
        tenant_id=str(tenant_id),
        omit_content=True,
    )
    parent_trace_id = parent_trace.trace_id
    with trace_scope(parent_trace):
        tp_header = inject_traceparent().get("traceparent")
    parent_trace.finish(status="success")
    assert tp_header

    res = await emb_job_mod.embedding_job(
        {"redis": redis, "job_id": "arq-emb-1"},
        str(kb_id),
        str(tenant_id),
        [{"text": "SECRET_EMAIL_CHUNK_SHOULD_NOT_LEAK", "chunk_index": 0}],
        traceparent=tp_header,
    )
    assert res["embedded_chunks"] == 1
    assert redis.enqueue_job.await_count == 1
    enq_kwargs = redis.enqueue_job.await_args.kwargs
    assert "traceparent" in enq_kwargs

    mock_neo4j = MagicMock()
    mock_neo4j.execute_write = AsyncMock(return_value=[])
    monkeypatch.setattr(graph_job_mod, "Neo4jRepository", lambda _tid: mock_neo4j)

    graph_res = await graph_job_mod.graph_update_job(
        {"job_id": "arq-graph-1"},
        str(kb_id),
        str(tenant_id),
        [{"chunk_id": "c1", "text": "SECRET_EMAIL_CHUNK_SHOULD_NOT_LEAK"}],
        traceparent=enq_kwargs["traceparent"],
    )
    assert graph_res["nodes_processed"] == 1

    # Tenant mismatch continues failing closed
    with pytest.raises(PermissionError, match="Tenant mismatch"):
        await emb_job_mod.embedding_job(
            {"redis": redis, "job_id": "arq-emb-bad"},
            str(kb_id),
            str(uuid.uuid4()),
            [{"text": "Cross-tenant attempt", "chunk_index": 0}],
        )

    _flush()
    spans = exporter.get_finished_spans()
    names = [s.name for s in spans]
    assert "arq_embedding_job" in names
    assert "arq_embedding_batch" in names
    assert "arq_graph_update_job" in names
    assert "arq_neo4j_graph_write" in names

    # Check shared trace_id via W3C traceparent
    emb_spans = [s for s in spans if s.name == "arq_embedding_job"]
    graph_spans = [s for s in spans if s.name == "arq_graph_update_job"]
    assert f"{emb_spans[0].context.trace_id:032x}" == parent_trace_id
    assert f"{graph_spans[0].context.trace_id:032x}" == parent_trace_id
    assert "SECRET_EMAIL_CHUNK_SHOULD_NOT_LEAK" not in _all_span_strings(spans)

    # Now verify LANGFUSE_TRACE_BACKGROUND_JOBS=false suppresses ARQ root traces safely
    exporter_off = _enable_langfuse(monkeypatch, pub_key="pk-lf-phase4a-bg-off", trace_bg=False)
    res_off = await emb_job_mod.embedding_job(
        {"redis": redis, "job_id": "arq-emb-off"},
        str(kb_id),
        str(tenant_id),
        [{"text": "Chunk without bg trace", "chunk_index": 0}],
    )
    assert res_off["embedded_chunks"] == 1
    _flush()
    assert "arq_embedding_job" not in [s.name for s in exporter_off.get_finished_spans()]


@pytest.mark.asyncio
async def test_phase4a_fail_open_and_disabled_mode_preserve_behavior(monkeypatch):
    # 1. Broken exporter must never fail ingestion or ARQ workers
    monkeypatch.setenv("LANGFUSE_ENABLED", "true")
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk-lf-phase4a-broken")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-lf-phase4a-broken")
    monkeypatch.setenv("LANGFUSE_BASE_URL", "http://localhost:3000")
    reset_langfuse_config_cache()
    get_langfuse_manager().configure_for_testing(span_exporter=_BrokenSpanExporter())
    _install_stub_gateway(monkeypatch)

    neo4j_mock = MagicMock()
    neo4j_mock.execute_write = AsyncMock(return_value=[])
    monkeypatch.setattr(graph_job_mod, "Neo4jRepository", lambda _tid: neo4j_mock)

    res_broken = await graph_job_mod.graph_update_job(
        {"job_id": "arq-broken"},
        str(uuid.uuid4()),
        str(uuid.uuid4()),
        [{"chunk_id": "c1", "text": "hello"}],
    )
    assert res_broken["nodes_processed"] == 1

    # 2. LANGFUSE_ENABLED=false must run cleanly with zero spans
    monkeypatch.setenv("LANGFUSE_ENABLED", "false")
    reset_langfuse_config_cache()
    get_langfuse_manager().reset()

    res_disabled = await graph_job_mod.graph_update_job(
        {"job_id": "arq-disabled"},
        str(uuid.uuid4()),
        str(uuid.uuid4()),
        [{"chunk_id": "c2", "text": "world"}],
    )
    assert res_disabled["nodes_processed"] == 1
