from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import pytest

from resolveai.agent.tools import cancel_order, refund_initiate
from resolveai.db.models import Customer, Order, Refund, User
from resolveai.db.redis_store import RedisStore
from resolveai.orders.client import OrderNotCancellableError, OrderNotRefundableError
from resolveai.utils.crypto import hash_token
from tests.enterprise_fixtures import auth_headers, build_test_app, register_org


def _seed_order(container, org_id: str, amount: float = 350.0, status: str = "delivered") -> int:
    with container.session_factory() as session:
        c = Customer(organization_id=org_id, name="Buyer", email=f"buyer-{amount}-{status}@example.com")
        session.add(c)
        session.flush()
        o = Order(organization_id=org_id, customer_id=c.id, product_name="Pro Gear", amount=amount, status=status)
        session.add(o)
        session.commit()
        return o.id


def test_refund_cannot_exceed_order_total_or_be_negative_or_duplicated(tmp_path):
    client, container, _llm = build_test_app(tmp_path)
    org = register_org(client, "FinSec Corp", "admin@finsec.com")
    org_id = org["organization"]["id"]
    order_id = _seed_order(container, org_id, amount=100.0, status="delivered")
    oc = container.agent_runtime.orders_client

    # Negative or zero refund blocked
    with pytest.raises(OrderNotRefundableError):
        oc.get_or_create_refund(order_id, 0.0, "key-zero", "bad", organization_id=org_id)
    with pytest.raises(OrderNotRefundableError):
        oc.get_or_create_refund(order_id, -25.0, "key-neg", "bad", organization_id=org_id)

    # Exceeding original order total blocked
    with pytest.raises(OrderNotRefundableError):
        oc.get_or_create_refund(order_id, 150.0, "key-over", "overcharge", organization_id=org_id)

    # Partial refund 60.0 succeeds; second refund 50.0 (total 110 > 100) is blocked even under a different thread/key!
    r1 = refund_initiate(oc, "thread-1", order_id, 60.0, "partial", 200.0, organization_id=org_id)
    assert r1.success
    r2 = refund_initiate(oc, "thread-2", order_id, 50.0, "double dip", 200.0, organization_id=org_id)
    assert not r2.success
    assert "exceeds" in (r2.error or "").lower() or "cannot be refunded" in (r2.error or "").lower()


def test_concurrent_refund_approvals_execute_at_most_once(tmp_path):
    client, container, llm = build_test_app(tmp_path)
    org = register_org(client, "ConcAppr Corp", "admin@concappr.com")
    org_id = org["organization"]["id"]
    hdr = auth_headers(org["access_token"])
    order_id = _seed_order(container, org_id, amount=450.0, status="delivered")

    llm.queue(json.dumps({"intent": "refund", "order_id": order_id, "amount": 450.0, "reason": "broken", "confidence": 0.95, "missing_field": None}))
    chat = client.post("/api/v1/chat", json={"message": f"Refund order {order_id}"}, headers=hdr).json()
    appr_id = chat["pending_approval"]["approval_id"]

    # Fire 6 concurrent approval requests simultaneously
    def approve(_):
        return client.post(
            f"/api/v1/approvals/{appr_id}",
            json={"approved": True, "reason": "race test"},
            headers=hdr,
        ).status_code

    with ThreadPoolExecutor(max_workers=6) as pool:
        codes = list(pool.map(approve, range(6)))

    assert codes.count(200) == 1, f"Expected exactly 1 approval to succeed, got {codes}"
    assert codes.count(409) == 5

    with container.session_factory() as session:
        refunds = session.query(Refund).filter_by(order_id=order_id).all()
        assert len(refunds) == 1
        assert refunds[0].status == "completed"


def test_cross_tenant_approval_and_duplicate_cancellation(tmp_path):
    client, container, llm = build_test_app(tmp_path)
    org_a = register_org(client, "Org A", "a@orga.com")
    org_b = register_org(client, "Org B", "b@orgb.com")
    order_a = _seed_order(container, org_a["organization"]["id"], amount=500.0, status="placed")

    # Cross-tenant approval attempt -> 404
    llm.queue(json.dumps({"intent": "refund", "order_id": order_a, "amount": 500.0, "reason": "damaged", "confidence": 0.95, "missing_field": None}))
    chat = client.post(
        "/api/v1/chat",
        json={"message": f"Refund order {order_a}"},
        headers=auth_headers(org_a["access_token"]),
    ).json()
    appr_id = chat["pending_approval"]["approval_id"]

    cross = client.post(
        f"/api/v1/approvals/{appr_id}",
        json={"approved": True},
        headers=auth_headers(org_b["access_token"]),
    )
    assert cross.status_code == 404

    # Duplicate cancellation
    oc = container.agent_runtime.orders_client
    c1 = cancel_order(oc, order_a, organization_id=org_a["organization"]["id"])
    assert c1.success
    c2 = cancel_order(oc, order_a, organization_id=org_a["organization"]["id"])
    assert not c2.success
    with pytest.raises(OrderNotCancellableError):
        oc.cancel_order(order_a, organization_id=org_a["organization"]["id"])


def test_expired_verification_and_reset_tokens_and_role_matrix(tmp_path):
    client, container, _llm = build_test_app(tmp_path)
    admin = register_org(client, "Matrix Corp", "admin@matrix.com")
    admin_hdr = auth_headers(admin["access_token"])

    # Force-expire email verification token and verify rejection
    with container.session_factory() as session:
        u = session.query(User).filter_by(email="admin@matrix.com").first()
        u.email_verification_expires_at = datetime.now(timezone.utc) - timedelta(minutes=5)
        u.password_reset_token_hash = hash_token("expired-reset-tok")
        u.password_reset_expires_at = datetime.now(timezone.utc) - timedelta(minutes=5)
        session.commit()

    assert client.post("/api/v1/auth/verify-email", json={"token": admin["verification_token"]}).status_code == 400
    assert client.post("/api/v1/auth/password-reset/confirm", json={"token": "expired-reset-tok", "new_password": "NewPassword123!"}).status_code == 400

    # Create supervisor and support_agent to test full RBAC matrix
    sup_inv = client.post("/api/v1/organizations/current/invitations", json={"email": "sup@matrix.com", "role_name": "supervisor"}, headers=admin_hdr).json()
    sup = client.post("/api/v1/organizations/invitations/accept", json={"token": sup_inv["invite_token"], "full_name": "Sup", "password": "Password123!"}).json()
    sup_hdr = auth_headers(sup["access_token"])

    agt_inv = client.post("/api/v1/organizations/current/invitations", json={"email": "agt@matrix.com", "role_name": "support_agent"}, headers=admin_hdr).json()
    agt = client.post("/api/v1/organizations/invitations/accept", json={"token": agt_inv["invite_token"], "full_name": "Agt", "password": "Password123!"}).json()
    agt_hdr = auth_headers(agt["access_token"])

    # Org settings (org:manage) -> admin 200, supervisor 403, agent 403
    assert client.patch("/api/v1/organizations/current", json={"refund_approval_cap": 250}, headers=admin_hdr).status_code == 200
    assert client.patch("/api/v1/organizations/current", json={"refund_approval_cap": 250}, headers=sup_hdr).status_code == 403
    assert client.patch("/api/v1/organizations/current", json={"refund_approval_cap": 250}, headers=agt_hdr).status_code == 403

    # Analytics (analytics:read) -> admin 200, supervisor 200, agent 403
    assert client.get("/api/v1/analytics/overview", headers=admin_hdr).status_code == 200
    assert client.get("/api/v1/analytics/overview", headers=sup_hdr).status_code == 200
    assert client.get("/api/v1/analytics/overview", headers=agt_hdr).status_code == 403

    # Integrations (integration:manage) -> admin 201, supervisor 403, agent 403
    assert client.post("/api/v1/integrations", json={"name": "T", "connector_type": "crm"}, headers=sup_hdr).status_code == 403
    assert client.post("/api/v1/integrations", json={"name": "T", "connector_type": "crm"}, headers=agt_hdr).status_code == 403

    # Shared rate limiting across simulated workers sharing RedisStore
    shared_redis = RedisStore(None, require_redis=False)
    for i in range(5):
        allowed, _ = shared_redis.check_rate_limit("worker-shared:user1", limit=5, window_seconds=60)
        assert allowed is True
    allowed_6, _ = shared_redis.check_rate_limit("worker-shared:user1", limit=5, window_seconds=60)
    assert allowed_6 is False
