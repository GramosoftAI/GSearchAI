"""Focused observability tests for Phase 4C Task 5: DBKB Visualization & Chat Session."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import types
import uuid
from unittest.mock import AsyncMock, MagicMock

from opentelemetry.sdk.trace.export import SpanExporter, SpanExportResult
import pytest

import app.core.config as config_mod
from app.core.multi_llm.types import LLMResponse
from app.core.observability import get_langfuse_manager, reset_langfuse_config_cache
from app.modules.database_knowledgebase.observability.langfuse_bridge import dbkb_workflow_trace
from app.modules.database_knowledgebase.services import chat_session_service as css_mod
from app.modules.database_knowledgebase.visualization.config_generator import (
    ChartConfigurationGenerator,
)
from app.modules.database_knowledgebase.visualization.models import (
    AnalyticalRole,
    ChartRecommendation,
    ChartType,
    ColumnProfile,
    DatasetProfile,
    PhysicalDataType,
    VisualizationKind,
)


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


def _enable_test_langfuse(monkeypatch, *, key: str, broken: bool = False):
    monkeypatch.setenv("LANGFUSE_ENABLED", "true")
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", f"pk-lf-{key}")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", f"sk-lf-{key}")
    monkeypatch.setenv("LANGFUSE_BASE_URL", "https://cloud.langfuse.com")
    monkeypatch.setenv("LANGFUSE_ENVIRONMENT", "test")
    monkeypatch.setenv("LANGFUSE_REDACT_CONTENT", "false")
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


def _sample_profile_and_rec(*, can_visualize: bool = True, kind: VisualizationKind = VisualizationKind.CHART):
    profile = DatasetProfile(
        row_count=2,
        column_count=2,
        truncated=False,
        columns=[
            ColumnProfile(
                name="PRIVATE_SCHEMA_4D82_dept",
                physical_type=PhysicalDataType.STRING,
                analytical_role=AnalyticalRole.DIMENSION,
                non_null_count=2,
                null_count=0,
                distinct_count=2,
            ),
            ColumnProfile(
                name="revenue",
                physical_type=PhysicalDataType.DECIMAL,
                analytical_role=AnalyticalRole.MEASURE,
                non_null_count=2,
                null_count=0,
                distinct_count=2,
            ),
        ],
    )
    rec = ChartRecommendation(
        can_visualize=can_visualize,
        visualization_kind=kind,
        recommended_chart_type=ChartType.BAR if can_visualize and kind == VisualizationKind.CHART else None,
        x_axis_column="PRIVATE_SCHEMA_4D82_dept" if can_visualize else None,
        y_axis_columns=["revenue"] if can_visualize else [],
        dimension_columns=["PRIVATE_SCHEMA_4D82_dept"] if can_visualize else [],
        measure_columns=["revenue"] if can_visualize else [],
        recommendation_reason="Categorical comparison",
    )
    return profile, rec


@pytest.mark.asyncio
async def test_visualization_config_generator_success_fallback_validation_and_privacy(monkeypatch):
    exporter = _enable_test_langfuse(monkeypatch, key="4c-viz-all")
    profile, rec = _sample_profile_and_rec()
    valid_json = json.dumps(
        {
            "chart_title": "PRIVATE_PROVIDER_RESPONSE_9C73 Title",
            "series_labels": {"revenue": "PRIVATE_CHART_DATA_5E41 Revenue"},
        }
    )

    fake_gw = types.SimpleNamespace(
        chat=AsyncMock(
            return_value=LLMResponse(
                text=valid_json,
                model="mock-viz-model",
                provider="deepinfra",
                tokens_prompt=10,
                tokens_completion=10,
                total_tokens=20,
                finish_reason="stop",
                latency_ms=12.0,
            )
        )
    )
    gen = ChartConfigurationGenerator(gateway=fake_gw)

    with dbkb_workflow_trace(
        name="database_kb_query",
        module="database_knowledgebase",
        entry_point="database_kb_http",
    ):
        # 1. LLM success
        res_ok = await gen.generate(
            user_question="PRIVATE_QUESTION_7F29 revenue by dept",
            recommendation=rec,
            profile=profile,
            sample_rows=[{"PRIVATE_SCHEMA_4D82_dept": "PRIVATE_CHART_DATA_5E41", "revenue": 100.5}],
        )
        assert res_ok.used_fallback is False
        assert res_ok.configuration.chart_title == "PRIVATE_PROVIDER_RESPONSE_9C73 Title"

        # 2. Deterministic non-chart path
        _, non_chart_rec = _sample_profile_and_rec(can_visualize=False, kind=VisualizationKind.NONE)
        res_det = await gen.generate("ignored", non_chart_rec, profile, [])
        assert res_det.used_fallback is False

        # 3. Gateway unavailable fallback
        monkeypatch.setattr(ChartConfigurationGenerator, "_get_or_create_default_gateway", classmethod(lambda cls: None))
        gen_no_gw = ChartConfigurationGenerator(gateway=None)
        res_nogw = await gen_no_gw.generate("ignored", rec, profile, [])
        assert res_nogw.used_fallback is True
        assert res_nogw.fallback_reason == "LLMGateway unavailable"

        # 4. Validation failure (unknown series_labels key)
        bad_val_gw = types.SimpleNamespace(
            chat=AsyncMock(
                return_value=LLMResponse(
                    text=json.dumps({"chart_title": "Bad", "series_labels": {"UNKNOWN_SECRET_COL": "X"}}),
                    model="mock-viz-model",
                    provider="deepinfra",
                    tokens_prompt=5,
                    tokens_completion=5,
                    total_tokens=10,
                    finish_reason="stop",
                    latency_ms=5.0,
                )
            )
        )
        gen_bad_val = ChartConfigurationGenerator(gateway=bad_val_gw)
        res_bad_val = await gen_bad_val.generate("PRIVATE_QUESTION_7F29", rec, profile, [])
        assert res_bad_val.used_fallback is True

        # 5. Gateway error fallback (must not leak raw exception message)
        err_gw = types.SimpleNamespace(chat=AsyncMock(side_effect=RuntimeError("Boom PRIVATE_SQL_8C31")))
        gen_err = ChartConfigurationGenerator(gateway=err_gw)
        res_err = await gen_err.generate("PRIVATE_QUESTION_7F29", rec, profile, [])
        assert res_err.used_fallback is True

    spans = _flush_spans(exporter)
    names = [_obs_name(s) for s in spans]
    assert names.count("database_kb_query") == 1  # No duplicate roots
    assert names.count("dbkb_visualization_request") == 5
    assert names.count("dbkb_visualization_context_preparation") == 3
    assert names.count("dbkb_visualization_generation") == 3
    assert names.count("dbkb_visualization_validation") == 2

    req_spans = [s for s in spans if _obs_name(s) == "dbkb_visualization_request"]
    assert [_meta(s, "resolution") for s in req_spans] == [
        "llm",
        "deterministic",
        "fallback",
        "fallback",
        "fallback",
    ]

    val_spans = [s for s in spans if _obs_name(s) == "dbkb_visualization_validation"]
    assert [_meta(s, "validation_passed") for s in val_spans] == ["true", "false"]

    blob = _all_span_blob(spans)
    for forbidden in (
        "PRIVATE_QUESTION_7F29",
        "PRIVATE_SCHEMA_4D82",
        "PRIVATE_CHART_DATA_5E41",
        "PRIVATE_PROVIDER_RESPONSE_9C73",
        "PRIVATE_SQL_8C31",
        "UNKNOWN_SECRET_COL",
    ):
        assert forbidden not in blob


@pytest.mark.asyncio
async def test_chat_session_service_crud_history_followup_and_privacy(monkeypatch):
    exporter = _enable_test_langfuse(monkeypatch, key="4c-chat-sess")
    kb_id = uuid.uuid4()
    tenant_id = uuid.uuid4()
    user_id = uuid.uuid4()
    sess_id = uuid.uuid4()
    now = datetime.now(timezone.utc)

    fake_session = types.SimpleNamespace(
        id=sess_id,
        db_knowledgebase_id=kb_id,
        tenant_id=tenant_id,
        user_id=user_id,
        title="PRIVATE_SESSION_6B20",
        message_count=2,
        last_message_at=now,
        created_at=now,
        updated_at=now,
    )
    fake_msg = types.SimpleNamespace(
        id=uuid.uuid4(),
        session_id=sess_id,
        db_knowledgebase_id=kb_id,
        tenant_id=tenant_id,
        user_id=user_id,
        question="PRIVATE_MESSAGE_A193",
        answer_text="PRIVATE_ANSWER_TEXT",
        sql_query="SELECT * FROM PRIVATE_SQL_8C31",
        columns=["col"],
        rows=[{"col": "val"}],
        row_count=1,
        visualization=None,
        grounding_status="VERIFIED",
        verification_status="PASSED",
        execution_time_ms=10.0,
        warnings=[],
        pipeline_trace=None,
        generation_metadata={},
        position=0,
        created_at=now,
    )

    class _FakeResult:
        def __init__(self, scalar_val=None, scalars_list=None, rowcount=1):
            self._scalar = scalar_val
            self._list = scalars_list or []
            self.rowcount = rowcount

        def scalar_one_or_none(self):
            return self._scalar

        def scalar(self):
            return self._scalar

        def scalars(self):
            return types.SimpleNamespace(all=lambda: list(self._list))

    async def _refresh(obj):
        if getattr(obj, "id", None) is None:
            obj.id = uuid.uuid4()
        if getattr(obj, "created_at", None) is None:
            obj.created_at = now
        if getattr(obj, "updated_at", None) is None:
            obj.updated_at = now

    db = types.SimpleNamespace(
        execute=AsyncMock(),
        add=MagicMock(),
        flush=AsyncMock(),
        commit=AsyncMock(),
        refresh=AsyncMock(side_effect=_refresh),
    )

    # Stub followup OpenAI client
    fake_openai_resp = types.SimpleNamespace(
        choices=[
            types.SimpleNamespace(
                message=types.SimpleNamespace(
                    content=json.dumps({"is_followup": True, "standalone_query": "PRIVATE_REWRITTEN"})
                )
            )
        ]
    )
    fake_openai_client = types.SimpleNamespace(
        chat=types.SimpleNamespace(
            completions=types.SimpleNamespace(create=AsyncMock(return_value=fake_openai_resp))
        )
    )
    monkeypatch.setattr(
        css_mod.DBKBChatSessionService,
        "_get_followup_client",
        classmethod(lambda cls, timeout_seconds=8.0: fake_openai_client),
    )

    with dbkb_workflow_trace(
        name="database_kb_query",
        module="database_knowledgebase",
        entry_point="database_kb_http",
    ):
        # 1. Create session
        await css_mod.DBKBChatSessionService.create_session(db, kb_id, tenant_id, user_id, title="PRIVATE_SESSION_6B20")

        # 2. Get session (found + not found)
        db.execute.return_value = _FakeResult(scalar_val=fake_session)
        assert await css_mod.DBKBChatSessionService.get_session(db, kb_id, sess_id, tenant_id, user_id) is fake_session
        db.execute.return_value = _FakeResult(scalar_val=None)
        assert await css_mod.DBKBChatSessionService.get_session(db, kb_id, sess_id, tenant_id, user_id) is None

        # 3. Get messages + load recent history (explicit + db)
        db.execute.return_value = _FakeResult(scalars_list=[fake_msg])
        msgs = await css_mod.DBKBChatSessionService.get_session_messages(db, kb_id, sess_id, tenant_id, user_id)
        assert len(msgs) == 1
        hist_exp = await css_mod.DBKBChatSessionService.load_recent_conversation_history(
            db, kb_id, sess_id, tenant_id, user_id, explicit_history=[{"question": "PRIVATE_MESSAGE_A193"}]
        )
        assert len(hist_exp) == 1
        db.execute.return_value = _FakeResult(scalars_list=[fake_msg])
        hist_db = await css_mod.DBKBChatSessionService.load_recent_conversation_history(
            db, kb_id, sess_id, tenant_id, user_id
        )
        assert len(hist_db) == 1

        # 4. Rename + delete
        db.execute.return_value = _FakeResult(scalar_val=fake_session)
        await css_mod.DBKBChatSessionService.rename_session(db, kb_id, sess_id, tenant_id, user_id, "NEW_SECRET_TITLE")
        db.execute.return_value = _FakeResult(rowcount=1)
        assert await css_mod.DBKBChatSessionService.delete_session(db, kb_id, sess_id, tenant_id, user_id) is True

        # 5. Save turn (creates new session)
        db.execute.return_value = _FakeResult(scalar_val=0)
        saved = await css_mod.DBKBChatSessionService.save_turn(
            db,
            kb_id,
            tenant_id,
            user_id,
            {"question": "PRIVATE_MESSAGE_A193", "answer_text": "ans", "sql_query": "SELECT * FROM PRIVATE_SQL_8C31"},
        )
        assert saved["success"] is True

        # 6. Follow-up resolution (LLM success + heuristic fallback)
        fu_llm = await css_mod.DBKBChatSessionService.resolve_followup_with_last_turn(
            "what about today?", hist_db
        )
        assert fu_llm.is_followup is True
        fake_openai_client.chat.completions.create.side_effect = RuntimeError("SECRET_OPENAI_ERR")
        fu_fb = await css_mod.DBKBChatSessionService.resolve_followup_with_last_turn(
            "what about yesterday?", hist_db
        )
        assert fu_fb.is_followup is True

        # 7. DB failure preserves exception type without leaking raw DB error message
        db.execute.side_effect = RuntimeError("DB failed SECRET_DB_CRED_999")
        with pytest.raises(RuntimeError, match="DB failed"):
            await css_mod.DBKBChatSessionService.get_session(db, kb_id, sess_id, tenant_id, user_id)

    spans = _flush_spans(exporter)
    names = [_obs_name(s) for s in spans]
    assert names.count("database_kb_query") == 1
    assert "dbkb_chat_session_create" in names
    assert "dbkb_chat_session_lookup" in names
    assert "dbkb_chat_session_history_load" in names
    assert "dbkb_chat_session_update" in names
    assert "dbkb_chat_session_persistence" in names
    assert "dbkb_chat_session_followup_resolution" in names

    blob = _all_span_blob(spans)
    for forbidden in (
        "PRIVATE_SESSION_6B20",
        "PRIVATE_MESSAGE_A193",
        "PRIVATE_SQL_8C31",
        "PRIVATE_REWRITTEN",
        "NEW_SECRET_TITLE",
        "SECRET_OPENAI_ERR",
        "SECRET_DB_CRED_999",
        str(sess_id),
        str(tenant_id),
        str(user_id),
        str(kb_id),
    ):
        assert forbidden not in blob


@pytest.mark.asyncio
async def test_task5_disabled_mode_and_exporter_outage_fail_open(monkeypatch):
    profile, rec = _sample_profile_and_rec(can_visualize=False, kind=VisualizationKind.NONE)
    gen = ChartConfigurationGenerator(gateway=None)

    # Disabled mode
    monkeypatch.setenv("LANGFUSE_ENABLED", "false")
    config_mod.get_settings.cache_clear()
    reset_langfuse_config_cache()
    res_dis = await gen.generate("ignored", rec, profile, [])
    assert res_dis.configuration.chart_title == "No Visualization Available"
    fu_dis = await css_mod.DBKBChatSessionService.resolve_followup_with_last_turn("hi", None)
    assert fu_dis.is_followup is False

    # Broken exporter fail-open
    _enable_test_langfuse(monkeypatch, key="4c-task5-brk", broken=True)
    with dbkb_workflow_trace(name="database_kb_query", module="database_knowledgebase"):
        res_brk = await gen.generate("ignored", rec, profile, [])
        assert res_brk.configuration.chart_title == "No Visualization Available"
        fu_brk = await css_mod.DBKBChatSessionService.resolve_followup_with_last_turn("hi", None)
        assert fu_brk.is_followup is False


@pytest.mark.asyncio
async def test_dbkb_chat_memory_ignores_standalone_queries_and_honors_toggle(monkeypatch):
    _enable_test_langfuse(monkeypatch, key="phase4c-chat-standalone")
    history = [
        {
            "question": "top 10 sales on last year",
            "sql_query": "SELECT * FROM public.sheet1 WHERE date >= '2026-01-01' AND date < '2027-01-01' LIMIT 10",
            "answer_text": "No records were found.",
            "row_count": 0,
        }
    ]
    llm_create = AsyncMock()
    fake_client = types.SimpleNamespace(
        chat=types.SimpleNamespace(completions=types.SimpleNamespace(create=llm_create))
    )
    monkeypatch.setattr(
        css_mod.DBKBChatSessionService,
        "_get_followup_client",
        classmethod(lambda cls, timeout_seconds=8.0: fake_client),
    )

    for q in ("list top 4 product sales", "list top 5 product sales", "top 10 sales on last year"):
        res = await css_mod.DBKBChatSessionService.resolve_followup_with_last_turn(q, history)
        assert res.is_followup is False
        assert res.effective_query == q
        assert res.previous_turn is None
    assert llm_create.await_count == 0

    # Follow-up cues still invoke follow-up resolution when memory is enabled
    llm_create.return_value = types.SimpleNamespace(
        choices=[
            types.SimpleNamespace(
                message=types.SimpleNamespace(
                    content=json.dumps({"is_followup": True, "standalone_query": "top 10 sales in 2024"})
                )
            )
        ]
    )
    fu = await css_mod.DBKBChatSessionService.resolve_followup_with_last_turn("what about 2024?", history)
    assert fu.is_followup is True
    assert fu.effective_query == "top 10 sales in 2024"

    # Disabling DB_KB_CHAT_MEMORY_ENABLED turns off history loading and follow-up rewriting
    monkeypatch.setenv("DB_KB_CHAT_MEMORY_ENABLED", "false")
    config_mod.get_settings.cache_clear()
    off_res = await css_mod.DBKBChatSessionService.resolve_followup_with_last_turn("what about 2024?", history)
    assert off_res.is_followup is False
    assert off_res.effective_query == "what about 2024?"
    off_hist = await css_mod.DBKBChatSessionService.load_recent_conversation_history(
        db=MagicMock(),
        kb_id=uuid.uuid4(),
        session_id=uuid.uuid4(),
        tenant_id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        explicit_history=history,
    )
    assert off_hist == []
