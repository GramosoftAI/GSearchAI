"""Focused observability tests for Phase 4C Task 4: Agent PDF Ingestion Observability."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import io
import json
import types
import uuid
from unittest.mock import AsyncMock, MagicMock

from fastapi import HTTPException, Request, UploadFile
from opentelemetry.sdk.trace.export import SpanExporter, SpanExportResult
import pytest

import app.core.config as config_mod
from app.core.observability import (
    get_langfuse_manager,
    reset_langfuse_config_cache,
    workflow_trace,
)
from app.modules.agents import routes as agents_routes
from app.modules.jobs import worker as jobs_worker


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
def _reset_obs(monkeypatch):
    for key in _ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    config_mod.get_settings.cache_clear()
    reset_langfuse_config_cache()
    mgr = get_langfuse_manager()
    mgr.reset()
    yield
    mgr.reset()
    config_mod.get_settings.cache_clear()
    reset_langfuse_config_cache()


def _enable_test_langfuse(
    monkeypatch,
    *,
    key: str,
    trace_background_jobs: bool = True,
    broken: bool = False,
):
    monkeypatch.setenv("LANGFUSE_ENABLED", "true")
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", f"pk-lf-{key}")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", f"sk-lf-{key}")
    monkeypatch.setenv("LANGFUSE_BASE_URL", "https://cloud.langfuse.com")
    monkeypatch.setenv("LANGFUSE_ENVIRONMENT", "test")
    monkeypatch.setenv("LANGFUSE_REDACT_CONTENT", "false")
    monkeypatch.setenv("LANGFUSE_TRACE_BACKGROUND_JOBS", "true" if trace_background_jobs else "false")
    monkeypatch.setenv("LANGFUSE_SAMPLE_RATE", "1.0")
    config_mod.get_settings.cache_clear()
    reset_langfuse_config_cache()
    exporter = _BrokenSpanExporter() if broken else _InMemorySpanExporter()
    get_langfuse_manager().configure_for_testing(span_exporter=exporter)
    return exporter


def _flush_spans(exporter: _InMemorySpanExporter) -> list:
    get_langfuse_manager().flush()
    return exporter.get_finished_spans()


def _span_attrs(span) -> dict:
    return dict(getattr(span, "attributes", {}) or {})


def _obs_name(span) -> str:
    attrs = _span_attrs(span)
    return str(attrs.get("langfuse.observation.name") or span.name or "")


def _meta(span, key: str) -> str:
    val = _span_attrs(span).get(f"langfuse.observation.metadata.{key}")
    if val is None:
        return ""
    return str(val).strip('"').lower()


def _all_span_blob(spans: list) -> str:
    parts = []
    for s in spans:
        parts.append(str(s.name))
        parts.append(json.dumps(_span_attrs(s), default=str))
    return "\n".join(parts)


def _make_request(headers: dict | None = None) -> Request:
    raw_headers = [
        (k.lower().encode("latin-1"), v.encode("latin-1"))
        for k, v in (headers or {}).items()
    ]
    return Request({"type": "http", "method": "POST", "path": "/", "headers": raw_headers})


def _make_upload(filename: str, data: bytes) -> UploadFile:
    return UploadFile(filename=filename, file=io.BytesIO(data))


def _fake_session_factory(execute_results: list):
    idx = {"i": 0}

    class _Scalars:
        def __init__(self, obj):
            self._obj = obj

        def first(self):
            return self._obj

    class _Res:
        def __init__(self, obj):
            self._obj = obj

        def scalars(self):
            return _Scalars(self._obj)

    @asynccontextmanager
    async def _ctx():
        async def _execute(*args, **kwargs):
            pos = idx["i"]
            idx["i"] += 1
            val = execute_results[pos] if pos < len(execute_results) else None
            return _Res(val)

        db = types.SimpleNamespace(
            execute=AsyncMock(side_effect=_execute),
            add=MagicMock(),
            commit=AsyncMock(),
        )
        yield db

    return _ctx


def _patch_common_deps(
    monkeypatch,
    *,
    tenant_id: str,
    user_id: str,
    agent_id: str,
    duplicate_kb=None,
    modified_kb=None,
    upload_error: Exception | None = None,
    job_id: str = "job-4c-123",
    bg_pdf_impl=None,
    bg_excel_impl=None,
):
    captured_tasks: list[tuple[str, dict]] = []

    monkeypatch.setattr(agents_routes, "get_tenant_and_user", lambda req: (tenant_id, user_id))
    monkeypatch.setattr(
        agents_routes,
        "AsyncSessionLocal",
        _fake_session_factory([duplicate_kb, modified_kb, None]),
    )

    class _FakeS3:
        def get_s3_url(self, tid: str, fn: str) -> str:
            return f"s3://bucket/{tid}/{fn}"

        async def store_file_if_not_duplicate(self, tid: str, fn: str, content: bytes):
            if upload_error is not None:
                raise upload_error
            return f"s3://bucket/{tid}/{fn}"

    monkeypatch.setattr("app.core.s3.S3StorageService", _FakeS3)

    class _FakeAgentService:
        def __init__(self, db, tid):
            pass

        async def get_agent(self, aid):
            return {"success": True, "data": {"agent": {"id": aid, "name": "SECRET_AGENT_NAME"}}}

    monkeypatch.setattr(agents_routes, "AgentService", _FakeAgentService)

    class _FakeJobService:
        def __init__(self, db, tid):
            pass

        async def create_job(self, uid, payload):
            return {"success": True, "data": {"job": types.SimpleNamespace(id=job_id)}}

    monkeypatch.setattr("app.modules.jobs.service.JobService", _FakeJobService)

    async def _fake_pdf_job(**kwargs):
        captured_tasks.append(("pdf", kwargs))
        if bg_pdf_impl is not None:
            return await bg_pdf_impl(**kwargs)

    async def _fake_excel_job(**kwargs):
        captured_tasks.append(("excel", kwargs))
        if bg_excel_impl is not None:
            return await bg_excel_impl(**kwargs)

    monkeypatch.setattr(jobs_worker, "run_pdf_ingestion_job", _fake_pdf_job)
    monkeypatch.setattr(jobs_worker, "run_excel_ingestion_job", _fake_excel_job)
    return captured_tasks


@pytest.mark.asyncio
async def test_instant_ingest_pdf_emits_route_spans_propagates_trace_and_redacts_secrets(monkeypatch):
    exporter = _enable_test_langfuse(monkeypatch, key="4c-agent-pdf")
    tenant_id = str(uuid.uuid4())
    user_id = str(uuid.uuid4())
    agent_id = str(uuid.uuid4())
    secret_bytes = b"%PDF-1.4 SECRET_PDF_BODY_CONTENT_99999"

    captured = _patch_common_deps(
        monkeypatch,
        tenant_id=tenant_id,
        user_id=user_id,
        agent_id=agent_id,
    )

    res = await agents_routes.instant_ingest_pdf(
        request=_make_request(),
        agent_id=agent_id,
        file=_make_upload("SECRET_CONFIDENTIAL_REPORT.pdf", secret_bytes),
    )
    await asyncio.sleep(0.05)

    assert res["success"] is True
    assert res["status"] == "queued"
    assert len(captured) == 1
    assert captured[0][0] == "pdf"
    assert "trace_correlation" in captured[0][1]

    spans = _flush_spans(exporter)
    names = [_obs_name(s) for s in spans]
    assert names.count("agent_instant_ingest_pdf") == 1
    assert names.count("agent_pdf_ingest_validation") == 1
    assert names.count("agent_pdf_ingest_upload") == 1
    assert names.count("agent_pdf_ingest_background_scheduling") == 1

    root = next(s for s in spans if _obs_name(s) == "agent_instant_ingest_pdf")
    val_sp = next(s for s in spans if _obs_name(s) == "agent_pdf_ingest_validation")
    upl_sp = next(s for s in spans if _obs_name(s) == "agent_pdf_ingest_upload")
    sch_sp = next(s for s in spans if _obs_name(s) == "agent_pdf_ingest_background_scheduling")

    assert val_sp.parent.span_id == root.context.span_id
    assert upl_sp.parent.span_id == root.context.span_id
    assert sch_sp.parent.span_id == root.context.span_id
    assert _meta(val_sp, "success") == "true"
    assert _meta(val_sp, "file_category") == "pdf"
    assert _meta(val_sp, "file_size_bytes") == str(len(secret_bytes))
    assert _meta(upl_sp, "success") == "true"
    assert _meta(sch_sp, "background_scheduled") == "true"
    assert _meta(sch_sp, "extraction_mode") == "pdf_ingestion"

    # Trace correlation points back to the HTTP root trace
    bg_corr = captured[0][1]["trace_correlation"]
    assert bg_corr.trace_id == format(root.context.trace_id, "032x")

    blob = _all_span_blob(spans)
    for forbidden in (
        "SECRET_PDF_BODY_CONTENT_99999",
        "SECRET_CONFIDENTIAL_REPORT.pdf",
        "SECRET_AGENT_NAME",
        tenant_id,
        user_id,
        agent_id,
    ):
        assert forbidden not in blob


@pytest.mark.asyncio
async def test_instant_ingest_pdf_validation_failures_and_spreadsheet_mode(monkeypatch):
    exporter = _enable_test_langfuse(monkeypatch, key="4c-agent-val")
    tenant_id = str(uuid.uuid4())
    user_id = str(uuid.uuid4())
    agent_id = str(uuid.uuid4())

    # 1. Unsupported format
    _patch_common_deps(monkeypatch, tenant_id=tenant_id, user_id=user_id, agent_id=agent_id)
    with pytest.raises(HTTPException) as exc_fmt:
        await agents_routes.instant_ingest_pdf(
            request=_make_request(),
            agent_id=agent_id,
            file=_make_upload("malware_SECRET_NAME.exe", b"abc"),
        )
    assert exc_fmt.value.status_code == 400

    # 2. Duplicate hash rejection
    _patch_common_deps(
        monkeypatch,
        tenant_id=tenant_id,
        user_id=user_id,
        agent_id=agent_id,
        duplicate_kb=types.SimpleNamespace(id=uuid.uuid4()),
    )
    with pytest.raises(HTTPException) as exc_dup:
        await agents_routes.instant_ingest_pdf(
            request=_make_request(),
            agent_id=agent_id,
            file=_make_upload("dup_SECRET.pdf", b"%PDF-1.4 dup"),
        )
    assert exc_dup.value.status_code == 400

    # 3. Spreadsheet mode
    captured = _patch_common_deps(monkeypatch, tenant_id=tenant_id, user_id=user_id, agent_id=agent_id)
    res_xlsx = await agents_routes.instant_ingest_pdf(
        request=_make_request(),
        agent_id=agent_id,
        file=_make_upload("payroll_SECRET.xlsx", b"fake-xlsx-bytes"),
    )
    await asyncio.sleep(0.05)
    assert res_xlsx["success"] is True
    assert captured[0][0] == "excel"

    spans = _flush_spans(exporter)
    val_spans = [s for s in spans if _obs_name(s) == "agent_pdf_ingest_validation"]
    assert [_meta(s, "resolution") for s in val_spans] == [
        "unsupported_format",
        "duplicate_rejected",
        "validated",
    ]
    assert _meta(val_spans[2], "file_category") == "spreadsheet"
    assert [_obs_name(s) for s in spans].count("agent_pdf_ingest_upload") == 1
    assert [_obs_name(s) for s in spans].count("agent_pdf_ingest_background_scheduling") == 1

    blob = _all_span_blob(spans)
    assert "malware_SECRET_NAME.exe" not in blob
    assert "dup_SECRET.pdf" not in blob
    assert "payroll_SECRET.xlsx" not in blob


@pytest.mark.asyncio
async def test_instant_ingest_pdf_reuses_existing_root_and_handles_upload_failure_without_leak(monkeypatch):
    exporter = _enable_test_langfuse(monkeypatch, key="4c-agent-reuse")
    tenant_id = str(uuid.uuid4())
    user_id = str(uuid.uuid4())
    agent_id = str(uuid.uuid4())
    _patch_common_deps(
        monkeypatch,
        tenant_id=tenant_id,
        user_id=user_id,
        agent_id=agent_id,
        upload_error=RuntimeError("S3 failed AWS_SECRET_KEY_123456"),
    )

    async with workflow_trace(name="outer_agent_workflow", module="agents", omit_content=True):
        with pytest.raises(HTTPException) as exc_upl:
            await agents_routes.instant_ingest_pdf(
                request=_make_request(),
                agent_id=agent_id,
                file=_make_upload("secret.pdf", b"%PDF-1.4 body"),
            )
    assert exc_upl.value.status_code == 500

    spans = _flush_spans(exporter)
    outer = next(s for s in spans if _obs_name(s) == "outer_agent_workflow")
    route_sp = next(s for s in spans if _obs_name(s) == "agent_instant_ingest_pdf")
    upload_sp = next(s for s in spans if _obs_name(s) == "agent_pdf_ingest_upload")
    assert route_sp.context.trace_id == outer.context.trace_id
    assert route_sp.parent.span_id == outer.context.span_id
    assert _meta(upload_sp, "success") == "false"
    assert _meta(upload_sp, "error_type") == "runtimeerror"
    assert "AWS_SECRET_KEY_123456" not in _all_span_blob(spans)


@pytest.mark.asyncio
async def test_instant_ingest_pdf_bg_suppression_disabled_and_exporter_outage(monkeypatch):
    tenant_id = str(uuid.uuid4())
    user_id = str(uuid.uuid4())
    agent_id = str(uuid.uuid4())

    # 1. Background tracing disabled suppresses downstream bg_pdf_ingestion_job
    exporter_bg = _enable_test_langfuse(monkeypatch, key="4c-agent-bgoff", trace_background_jobs=False)
    monkeypatch.setattr(jobs_worker, "_run_pdf_ingestion_job_impl", AsyncMock(return_value={"ok": True}))
    await jobs_worker.run_pdf_ingestion_job(
        tenant_id=tenant_id,
        user_id=user_id,
        agent_id=agent_id,
        job_id="job-suppressed",
        filename="secret.pdf",
        content=b"%PDF-1.4",
    )
    assert _flush_spans(exporter_bg) == []

    # 2. Langfuse disabled mode preserves HTTP response
    monkeypatch.setenv("LANGFUSE_ENABLED", "false")
    config_mod.get_settings.cache_clear()
    reset_langfuse_config_cache()
    _patch_common_deps(monkeypatch, tenant_id=tenant_id, user_id=user_id, agent_id=agent_id)
    res_dis = await agents_routes.instant_ingest_pdf(
        request=_make_request(),
        agent_id=agent_id,
        file=_make_upload("doc.pdf", b"%PDF-1.4"),
    )
    await asyncio.sleep(0.05)
    assert res_dis["success"] is True
    assert res_dis["status"] == "queued"

    # 3. Exporter outage fail-open
    _enable_test_langfuse(monkeypatch, key="4c-agent-brk", broken=True)
    _patch_common_deps(monkeypatch, tenant_id=tenant_id, user_id=user_id, agent_id=agent_id)
    res_brk = await agents_routes.instant_ingest_pdf(
        request=_make_request(),
        agent_id=agent_id,
        file=_make_upload("doc2.pdf", b"%PDF-1.4"),
    )
    await asyncio.sleep(0.05)
    assert res_brk["success"] is True
    assert res_brk["status"] == "queued"
