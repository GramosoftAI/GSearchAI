"""Integration tests for Phase 6 Tenant/Admin Privacy Gateway REST API & RBAC."""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
import uuid

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from app.core.database import get_db
from app.modules.privacy_gateway.models import PrivacyAuditEventModel, PrivacyPolicyModel
from app.modules.privacy_gateway.routes import router as pgw_router


class _FakeResult:
    def __init__(self, rows=None, scalar=None):
        self._rows = list(rows or [])
        self._scalar = scalar

    def scalar_one_or_none(self):
        return self._scalar

    def scalars(self):
        return self

    def all(self):
        return list(self._rows)


class _FakeAdminDB:
    def __init__(self, users_by_id: dict[str, object]) -> None:
        self.users_by_id = users_by_id
        self.policies: dict[str, PrivacyPolicyModel] = {}
        self.audit_events: list[PrivacyAuditEventModel] = []
        self.committed = 0

    def get_bind(self):
        return SimpleNamespace(dialect=SimpleNamespace(name="sqlite"))

    def add(self, obj):
        if isinstance(obj, PrivacyPolicyModel):
            self.policies[str(obj.id)] = obj
        elif isinstance(obj, PrivacyAuditEventModel):
            if getattr(obj, "id", None) is None:
                obj.id = uuid.uuid4()
            if getattr(obj, "occurred_at", None) is None:
                obj.occurred_at = datetime.now(timezone.utc)
            self.audit_events.append(obj)

    async def flush(self):
        return None

    async def commit(self):
        self.committed += 1

    async def execute(self, stmt):
        sql_text = str(stmt)
        if "FROM users" in sql_text or "users." in sql_text:
            for param in stmt.compile().params.values():
                u = self.users_by_id.get(str(param))
                if u is not None:
                    return _FakeResult(scalar=u)
            return _FakeResult(scalar=None)
        if "privacy_policies" in sql_text:
            params = stmt.compile().params
            tid = str(next((v for k, v in params.items() if "tenant_id" in k), ""))
            pid = next((str(v) for k, v in params.items() if k.startswith("id") or "policy" in k), None)
            matches = [
                p for p in self.policies.values()
                if (not tid or str(p.tenant_id) == tid) and (not pid or str(p.id) == pid)
            ]
            return _FakeResult(rows=matches, scalar=matches[0] if matches else None)
        if "privacy_audit_events" in sql_text:
            params = stmt.compile().params
            tid = str(next((v for k, v in params.items() if "tenant_id" in k), ""))
            matches = [e for e in self.audit_events if not tid or str(e.tenant_id) == tid]
            return _FakeResult(rows=matches)
        return _FakeResult()


def _build_admin_test_app(db: _FakeAdminDB, *, req_tenant: str | None, req_user: str | None) -> TestClient:
    app = FastAPI()

    @app.middleware("http")
    async def _inject_state(request, call_next):
        request.state.tenant_id = req_tenant
        request.state.user_id = req_user
        return await call_next(request)

    app.include_router(pgw_router)

    async def _override_db():
        yield db

    app.dependency_overrides[get_db] = _override_db
    return TestClient(app)


def test_admin_api_rejects_unauthenticated_and_non_admin_and_cross_tenant():
    tenant_a = str(uuid.uuid4())
    tenant_b = str(uuid.uuid4())
    admin_a = str(uuid.uuid4())
    normal_a = str(uuid.uuid4())

    db = _FakeAdminDB(
        users_by_id={
            admin_a: SimpleNamespace(id=uuid.UUID(admin_a), tenant_id=uuid.UUID(tenant_a), is_active=True, is_admin=True, role="admin"),
            normal_a: SimpleNamespace(id=uuid.UUID(normal_a), tenant_id=uuid.UUID(tenant_a), is_active=True, is_admin=False, role="user"),
        }
    )

    assert _build_admin_test_app(db, req_tenant=None, req_user=None).get("/api/v1/privacy-gateway/status").status_code == 401
    assert _build_admin_test_app(db, req_tenant=tenant_a, req_user=normal_a).get("/api/v1/privacy-gateway/status").status_code == 403
    assert _build_admin_test_app(db, req_tenant=tenant_b, req_user=admin_a).get("/api/v1/privacy-gateway/status").status_code == 403


def test_admin_api_policy_lifecycle_floor_enforcement_and_audit():
    tenant_a = str(uuid.uuid4())
    admin_a = str(uuid.uuid4())
    db = _FakeAdminDB(
        users_by_id={
            admin_a: SimpleNamespace(id=uuid.UUID(admin_a), tenant_id=uuid.UUID(tenant_a), is_active=True, is_admin=True, role="admin"),
        }
    )
    client = _build_admin_test_app(db, req_tenant=tenant_a, req_user=admin_a)

    # 1. Status check
    st = client.get("/api/v1/privacy-gateway/status")
    assert st.status_code == 200
    assert st.json()["enforce_secret_redaction"] is True

    # 2. Cannot weaken mandatory secret rules via tenant policy API
    weak = client.post(
        "/api/v1/privacy-gateway/policies",
        json={"name": "weaken_secrets", "entity_type": "API_KEY", "entity_category": "secret", "action": "allow"},
    )
    assert weak.status_code == 400

    # 3. Valid policy creation succeeds & records audit event
    created = client.post(
        "/api/v1/privacy-gateway/policies",
        json={"name": "block_aadhaar", "entity_type": "IN_AADHAAR", "action": "block", "priority": 500},
    )
    assert created.status_code == 201
    pid = created.json()["policy"]["id"]
    assert created.json()["policy"]["is_mandatory"] is False

    # 4. Preview deterministic evaluation reflects new policy
    prev = client.post(
        "/api/v1/privacy-gateway/policies/evaluate-preview",
        json={"entity_type": "IN_AADHAAR", "category": "indian_id", "confidence": 0.99},
    )
    assert prev.status_code == 200
    assert prev.json()["action"] == "block"
    assert prev.json()["is_blocked"] is True

    # 5. Update increments version & audits safely
    upd = client.patch(f"/api/v1/privacy-gateway/policies/{pid}", json={"action": "redact"})
    assert upd.status_code == 200
    assert upd.json()["policy"]["current_version"] == 2

    # 6. Audit events endpoint lists structured events with zero plaintext
    aud = client.get("/api/v1/privacy-gateway/audit-events")
    assert aud.status_code == 200
    assert len(aud.json()["events"]) == 2
