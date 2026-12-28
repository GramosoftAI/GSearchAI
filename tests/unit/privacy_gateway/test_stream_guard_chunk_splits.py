"""Unit tests for Phase 5 StreamPrivacyGuard chunk-split buffering and abort safety."""

from __future__ import annotations

import pytest

from app.modules.privacy_gateway.config import PrivacyGatewayConfig
from app.modules.privacy_gateway.enforcement import ResponseInspector, StreamPrivacyGuard
from app.modules.privacy_gateway.schemas import PrivacyRequestContext
from app.modules.privacy_gateway.service import PrivacyGateway


def _make_ctx(req_id: str = "req-stream-1") -> PrivacyRequestContext:
    return PrivacyRequestContext(
        request_id=req_id,
        tenant_id="11111111-1111-1111-1111-111111111111",
        user_id="22222222-2222-2222-2222-222222222222",
        session_id="33333333-3333-3333-3333-333333333333",
        agent_id="44444444-4444-4444-4444-444444444444",
        source_module="rag_websocket",
        purpose="stream_answer",
    )


def test_stream_guard_buffers_split_gateway_placeholder():
    gw = PrivacyGateway(PrivacyGatewayConfig(enabled=True, enable_nlp_ner=False))
    ctx = _make_ctx("req-split-placeholder")
    san, scope = gw.sanitize("Contact arun@example.com for details.", context=ctx)
    token = scope.metadata_list()[0].placeholder

    guard = StreamPrivacyGuard(
        inspector=ResponseInspector(gateway=gw),
        context=ctx,
        sanitization=san,
        scope=scope,
        allow_restoration=True,
        authorizer=lambda tok, etype, ctx_arg: True,
        scrub_leaked_secrets=True,
        scrub_leaked_pii=False,
    )

    # Split the exact gateway token across tiny slices
    deltas = ["Hello ", token[:4], token[4:10], token[10:], " bye."]
    emitted = []
    for d in deltas:
        out = guard.process_delta(d)
        # Never leak raw partial '<EMAIL_gw_...'
        assert "<EMAIL" not in out
        if out:
            emitted.append(out)
    emitted.append(guard.finalize())

    full = "".join(emitted)
    assert full == "Hello arun@example.com bye."
    assert "<EMAIL" not in full


def test_stream_guard_neutralizes_forged_split_placeholder():
    gw = PrivacyGateway(PrivacyGatewayConfig(enabled=True, enable_nlp_ner=False))
    ctx = _make_ctx("req-forged-token")
    san, scope = gw.sanitize("Hi user", context=ctx)

    guard = StreamPrivacyGuard(
        inspector=ResponseInspector(gateway=gw),
        context=ctx,
        sanitization=san,
        scope=scope,
        strict_unowned_placeholders=True,
    )
    forged = "<PERSON_gw_deadbeef1234>"
    out_parts = [
        guard.process_delta("User is "),
        guard.process_delta(forged[:8]),
        guard.process_delta(forged[8:]),
        guard.process_delta(" ok."),
        guard.finalize(),
    ]
    full = "".join(out_parts)
    assert forged not in full
    assert "[UNVERIFIED_PLACEHOLDER]" in full
    assert forged in guard.untrusted_placeholders_rejected


def test_stream_guard_scrubs_split_api_secret_across_deltas():
    gw = PrivacyGateway(PrivacyGatewayConfig(enabled=True, enable_nlp_ner=False))
    ctx = _make_ctx("req-split-secret")
    guard = StreamPrivacyGuard(
        inspector=ResponseInspector(gateway=gw),
        context=ctx,
        scrub_leaked_secrets=True,
        scrub_leaked_pii=False,
    )

    secret = "sk-proj-TestSecretKeyValue1234567890ABCDEF"
    chunks = ["Here is key: ", "sk-proj-", "TestSecretKeyValue", "1234567890ABCDEF", " done."]
    emitted = []
    for c in chunks:
        out = guard.process_delta(c)
        assert "TestSecretKeyValue" not in out
        if out:
            emitted.append(out)
    emitted.append(guard.finalize())

    full = "".join(emitted)
    assert "TestSecretKeyValue" not in full
    assert secret not in full
    assert "[REDACTED_SECRET]" in full
    assert guard.had_leaked_secrets is True


def test_stream_guard_hold_for_receipt_and_abort():
    gw = PrivacyGateway(PrivacyGatewayConfig(enabled=True, enable_nlp_ner=False))
    ctx = _make_ctx("req-hold")
    san, scope = gw.sanitize("Email arun@example.com", context=ctx)

    guard = StreamPrivacyGuard(
        inspector=ResponseInspector(gateway=gw),
        context=ctx,
        sanitization=san,
        scope=scope,
        allow_restoration=True,
        hold_for_receipt=True,
        authorizer=lambda tok, etype, c: True,
    )
    assert guard.process_delta("Buffered part ") == ""
    assert guard.process_delta(scope.metadata_list()[0].placeholder) == ""
    guard.abort()
    assert guard.finalize() == ""
