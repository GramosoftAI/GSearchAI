"""Phase 7 Latency & Streaming Throughput Benchmarks for GSearchAI Privacy Gateway."""

from __future__ import annotations

import time
import uuid

from app.modules.privacy_gateway.config import PrivacyGatewayConfig
from app.modules.privacy_gateway.enforcement import ResponseInspector, StreamPrivacyGuard
from app.modules.privacy_gateway.schemas import PrivacyRequestContext
from app.modules.privacy_gateway.service import PrivacyGateway


def test_medium_sanitize_and_stream_guard_latency_overhead():
    gw = PrivacyGateway(PrivacyGatewayConfig(enabled=True, enable_nlp_ner=True))
    ctx = PrivacyRequestContext(
        request_id="req-bench-lat",
        tenant_id=str(uuid.uuid4()),
        user_id=str(uuid.uuid4()),
        session_id=str(uuid.uuid4()),
        agent_id=str(uuid.uuid4()),
        source_module="benchmark",
        purpose="latency",
    )

    sample = (
        "Customer Arun Kumar (arun@example.com, PAN ABCPE1234F, +91 9876543210) "
        "queried Q4 revenue breakdown across Mumbai branch accounts. "
    ) * 10  # ~1.4 KB

    t0 = time.perf_counter()
    san, scope = gw.sanitize(sample, context=ctx)
    sanitize_ms = (time.perf_counter() - t0) * 1000.0
    assert san.masked_count > 0
    assert sanitize_ms < 1500.0, f"1.4KB sanitize took {sanitize_ms:.1f}ms"

    guard = StreamPrivacyGuard(
        inspector=ResponseInspector(gateway=gw),
        context=ctx,
        sanitization=san,
        scope=scope,
        scrub_leaked_secrets=True,
        scrub_leaked_pii=False,
    )
    first_ph = scope.metadata_list()[0].placeholder
    deltas = ["Summary ", "for ", first_ph[:6], first_ph[6:], " complete. "] * 20
    t1 = time.perf_counter()
    for d in deltas:
        guard.process_delta(d)
    guard.finalize()
    stream_ms = (time.perf_counter() - t1) * 1000.0
    assert stream_ms < 500.0, f"100-delta stream guard took {stream_ms:.1f}ms"
