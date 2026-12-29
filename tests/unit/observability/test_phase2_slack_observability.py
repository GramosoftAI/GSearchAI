"""Focused tests for Phase 2 Module 2D: Slack webhook dispatch & worker RAG observability."""

from __future__ import annotations

import hashlib
import hmac
import json
import time
import types
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi import BackgroundTasks, Request
from opentelemetry.sdk.trace.export import SpanExporter, SpanExportResult
import pytest

from app.core.observability import (
    get_active_trace,
    get_langfuse_manager,
    reset_langfuse_config_cache,
)
from app.modules.connectors.slack.routes import slack_events_webhook
from app.modules.connectors.slack.worker import process_slack_event_task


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


def _enable_langfuse(monkeypatch, *, key: str, redact_content: bool = False) -> _InMemorySpanExporter:
    monkeypatch.setenv("LANGFUSE_ENABLED", "true")
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", f"pk-lf-{key}")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", f"sk-lf-{key}")
    monkeypatch.setenv("LANGFUSE_BASE_URL", "http://localhost:3000")
    monkeypatch.setenv("LANGFUSE_ENVIRONMENT", "test")
    monkeypatch.setenv("LANGFUSE_REDACT_CONTENT", "true" if redact_content else "false")
    monkeypatch.setenv("LANGFUSE_TRACE_BACKGROUND_JOBS", "true")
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
async def test_slack_webhook_and_worker_linked_trace_without_bot_token_leakage(monkeypatch):
    exporter = _enable_langfuse(monkeypatch, key="slack-obs-1")

    tenant_id = str(uuid.uuid4())
    agent_id = str(uuid.uuid4())
    team_id = "T01ABCDEF"
    channel_id = "C01XYZ987"
    slack_user = "U01USER99"
    signing_secret = "slack-signing-secret-super-secret-xyz"
    secret_bot_token = "xoxb-1234567890-secret-slack-bot-token-value"

    payload_dict = {
        "type": "event_callback",
        "event_id": "Ev01TEST123",
        "team_id": team_id,
        "event": {
            "type": "app_mention",
            "user": slack_user,
            "text": "<@U01BOT> What is the SLA uptime?",
            "channel": channel_id,
            "ts": "1700000000.000100",
        },
    }
    raw_body = json.dumps(payload_dict).encode("utf-8")
    ts_str = str(int(time.time()))
    basestring = f"v0:{ts_str}:{raw_body.decode('utf-8')}".encode("utf-8")
    sig = "v0=" + hmac.new(signing_secret.encode("utf-8"), basestring, hashlib.sha256).hexdigest()

    async def _receive():
        return {"type": "http.request", "body": raw_body, "more_body": False}

    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/api/v1/slack/events",
            "headers": [
                (b"x-slack-request-timestamp", ts_str.encode("utf-8")),
                (b"x-slack-signature", sig.encode("utf-8")),
            ],
        },
        receive=_receive,
    )

    fake_conn = types.SimpleNamespace(
        tenant_id=tenant_id,
        agent_id=agent_id,
        bot_user_id="U01BOT",
        bot_access_token_encrypted="enc-blob",
        is_active=True,
    )
    fake_db = AsyncMock()
    exec_res = MagicMock()
    exec_res.scalars.return_value.first.return_value = fake_conn
    fake_db.execute = AsyncMock(return_value=exec_res)

    class _FakeDBCtx:
        async def __aenter__(self):
            return fake_db

        async def __aexit__(self, *args):
            return False

    fake_settings = types.SimpleNamespace(slack_signing_secret=signing_secret)
    bg_tasks = BackgroundTasks()

    with patch("app.modules.connectors.slack.routes.get_settings", return_value=fake_settings), \
         patch("app.modules.connectors.slack.routes.AsyncSessionLocal", return_value=_FakeDBCtx()), \
         patch("app.modules.connectors.slack.service.SlackService.record_event_dedup", AsyncMock(return_value=True)), \
         patch("app.modules.connectors.slack.service.SlackService.get_connection_for_event", AsyncMock(return_value=fake_conn)):
        resp = await slack_events_webhook(request=request, background_tasks=bg_tasks)

    assert resp == {"status": "queued"}
    assert len(bg_tasks.tasks) == 1
    assert get_active_trace() is None

    # Execute the queued worker coroutine under realistic mocked DB / RAG / Slack client
    posted_msgs = []

    class _FakeSlackClient:
        async def post_message(self, *, bot_token, channel, text, thread_ts=None):
            posted_msgs.append({"channel": channel, "text": text, "thread_ts": thread_ts})
            return {"ok": True}

    async def _fake_execute_rag(*, query, **kwargs):
        tr = get_active_trace()
        assert tr is not None
        assert tr.trace_name == "slack_event_processing"
        with tr.span("rag_execute", input=query):
            pass
        return {
            "answer": "Our SLA guarantees 99.95% monthly uptime.",
            "sources": [{"source": "SLA.pdf"}],
            "session_id": kwargs.get("session_id"),
            "escalation_detected": False,
        }

    with patch("app.modules.connectors.slack.worker.AsyncSessionLocal", return_value=_FakeDBCtx()), \
         patch("app.modules.connectors.slack.worker.decrypt_token", return_value=secret_bot_token), \
         patch("app.modules.connectors.slack.worker.SlackClient", return_value=_FakeSlackClient()), \
         patch("app.modules.connectors.slack.worker.execute_rag", side_effect=_fake_execute_rag):
        await bg_tasks.tasks[0]()

    assert len(posted_msgs) == 1
    assert "99.95%" in posted_msgs[0]["text"]
    assert get_active_trace() is None

    spans = _flush_spans(exporter)
    names = {_obs_name(sp) for sp in spans}
    assert "slack_webhook_dispatch" in names
    assert "slack_event_processing" in names
    assert "rag_execute" in names
    assert "slack_post_message" in names

    dispatch_sp = next(sp for sp in spans if _obs_name(sp) == "slack_webhook_dispatch")
    worker_sp = next(sp for sp in spans if _obs_name(sp) == "slack_event_processing")
    rag_exec_sp = next(sp for sp in spans if _obs_name(sp) == "rag_execute")
    assert worker_sp.context.trace_id != dispatch_sp.context.trace_id
    assert rag_exec_sp.context.trace_id == worker_sp.context.trace_id
    assert format(dispatch_sp.context.trace_id, "032x") in str(
        (worker_sp.attributes or {}).get("langfuse.trace.metadata.parent_trace_id")
    )

    serialized = json.dumps([dict(getattr(sp, "attributes", {}) or {}) for sp in spans])
    assert secret_bot_token not in serialized
    assert signing_secret not in serialized


@pytest.mark.asyncio
async def test_slack_worker_error_and_disabled_mode_preserve_behavior(monkeypatch):
    exporter = _enable_langfuse(monkeypatch, key="slack-err-1")

    tenant_id = str(uuid.uuid4())
    agent_id = str(uuid.uuid4())
    fake_conn = types.SimpleNamespace(
        tenant_id=tenant_id,
        agent_id=agent_id,
        bot_user_id="U01BOT",
        bot_access_token_encrypted="enc-blob",
        is_active=True,
    )
    fake_db = AsyncMock()
    exec_res = MagicMock()
    exec_res.scalars.return_value.first.return_value = fake_conn
    fake_db.execute = AsyncMock(return_value=exec_res)

    class _FakeDBCtx:
        async def __aenter__(self):
            return fake_db

        async def __aexit__(self, *args):
            return False

    posted_msgs = []

    class _FakeSlackClient:
        async def post_message(self, *, bot_token, channel, text, thread_ts=None):
            posted_msgs.append(text)
            return {"ok": True}

    with patch("app.modules.connectors.slack.worker.AsyncSessionLocal", return_value=_FakeDBCtx()), \
         patch("app.modules.connectors.slack.worker.decrypt_token", return_value="xoxb-secret"), \
         patch("app.modules.connectors.slack.worker.SlackClient", return_value=_FakeSlackClient()), \
         patch("app.modules.connectors.slack.worker.execute_rag", AsyncMock(side_effect=RuntimeError("RAG timeout"))):
        await process_slack_event_task(
            tenant_id=tenant_id,
            agent_id=agent_id,
            channel_id="C01ERR",
            query="Help me check outage",
            team_id="T01ERR",
            user_id="U01ERR",
        )

    assert len(posted_msgs) == 1
    assert "encountered an error" in posted_msgs[0].lower()
    spans = _flush_spans(exporter)
    assert any(_obs_name(sp) == "slack_event_processing" for sp in spans)

    # Disabled mode emits zero spans
    get_langfuse_manager().reset()
    monkeypatch.setenv("LANGFUSE_ENABLED", "false")
    reset_langfuse_config_cache()
    posted_msgs.clear()
    with patch("app.modules.connectors.slack.worker.AsyncSessionLocal", return_value=_FakeDBCtx()), \
         patch("app.modules.connectors.slack.worker.decrypt_token", return_value="xoxb-secret"), \
         patch("app.modules.connectors.slack.worker.SlackClient", return_value=_FakeSlackClient()), \
         patch("app.modules.connectors.slack.worker.execute_rag", AsyncMock(return_value={"answer": "OK", "sources": []})):
        await process_slack_event_task(
            tenant_id=tenant_id,
            agent_id=agent_id,
            channel_id="C01OFF",
            query="Hello",
            team_id="T01OFF",
            user_id="U01OFF",
        )
    assert len(posted_msgs) == 1
