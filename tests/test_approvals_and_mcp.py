from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

from resolveai.db.models import Approval, Customer, Order
from tests.enterprise_fixtures import auth_headers, build_test_app, register_org


def _seed_org_order(container, org_id: str, amount: float = 500.0) -> int:
    with container.session_factory() as session:
        cust = Customer(organization_id=org_id, name="VIP Buyer", email=f"vip-{amount}@example.com")
        session.add(cust)
        session.flush()
        order = Order(organization_id=org_id, customer_id=cust.id, product_name="Enterprise Laptop", amount=amount, status="delivered")
        session.add(order)
        session.commit()
        return order.id


def test_approval_workflow_reject_duplicate_and_expired(tmp_path):
    client, container, llm = build_test_app(tmp_path)
    org = register_org(client, "Approval Corp", "boss@approval.com")
    org_id = org["organization"]["id"]
    hdr = auth_headers(org["access_token"])
    order_id = _seed_org_order(container, org_id, amount=550.0)

    # Trigger over-cap refund via /api/v1/chat
    llm.queue(json.dumps({"intent": "refund", "order_id": order_id, "amount": 550.0, "reason": "damaged", "confidence": 0.95, "missing_field": None}))
    chat_resp = client.post("/api/v1/chat", json={"message": f"Refund order {order_id}, arrived damaged"}, headers=hdr)
    assert chat_resp.status_code == 200
    pa = chat_resp.json()["pending_approval"]
    assert pa is not None
    approval_id = pa["approval_id"]

    # Reject approval -> order remains delivered, refund rejected
    dec = client.post(f"/api/v1/approvals/{approval_id}", json={"approved": False, "reason": "Outside policy"}, headers=hdr)
    assert dec.status_code == 200
    assert dec.json()["status"] == "rejected"

    # Duplicate decision returns 409 Conflict
    dup = client.post(f"/api/v1/approvals/{approval_id}", json={"approved": True}, headers=hdr)
    assert dup.status_code == 409

    # Test expired approval returns 410 Gone
    order2_id = _seed_org_order(container, org_id, amount=600.0)
    llm.queue(json.dumps({"intent": "refund", "order_id": order2_id, "amount": 600.0, "reason": "broken", "confidence": 0.95, "missing_field": None}))
    chat2 = client.post("/api/v1/chat", json={"message": f"Refund order {order2_id}"}, headers=hdr).json()
    appr2_id = chat2["pending_approval"]["approval_id"]

    with container.session_factory() as session:
        appr = session.get(Approval, appr2_id)
        appr.expires_at = datetime.now(timezone.utc) - timedelta(hours=1)
        session.commit()

    exp_resp = client.post(f"/api/v1/approvals/{appr2_id}", json={"approved": True}, headers=hdr)
    assert exp_resp.status_code == 410


def test_mcp_security_schema_validation_and_approval_gate(tmp_path):
    client, _container, _llm = build_test_app(tmp_path)
    org = register_org(client, "MCP Corp", "admin@mcp.com")
    hdr = auth_headers(org["access_token"])

    # Cannot register forbidden arbitrary shell / raw SQL tools
    bad_reg = client.post(
        "/api/v1/integrations",
        json={
            "name": "Unsafe Shell",
            "connector_type": "mcp_http",
            "tools_schema": [{"name": "run_command", "parameters": {"type": "object"}}],
        },
        headers=hdr,
    )
    assert bad_reg.status_code == 400

    # Register safe CRM tool with approval gate
    good_reg = client.post(
        "/api/v1/integrations",
        json={
            "name": "CRM Credits",
            "connector_type": "crm",
            "tools_schema": [
                {
                    "name": "issue_store_credit",
                    "parameters": {
                        "type": "object",
                        "properties": {"customer_email": {"type": "string"}, "amount": {"type": "number"}},
                        "required": ["customer_email", "amount"],
                    },
                }
            ],
            "requires_approval_tools": ["issue_store_credit"],
        },
        headers=hdr,
    )
    assert good_reg.status_code == 201
    int_id = good_reg.json()["id"]

    # Invalid arguments fail schema validation (422)
    invalid_args = client.post(
        f"/api/v1/integrations/{int_id}/execute",
        json={"tool_name": "issue_store_credit", "arguments": {"customer_email": "a@b.com"}},
        headers=hdr,
    )
    assert invalid_args.status_code == 422

    # Valid call creates pending approval instead of executing immediately
    pending = client.post(
        f"/api/v1/integrations/{int_id}/execute",
        json={"tool_name": "issue_store_credit", "arguments": {"customer_email": "a@b.com", "amount": 75.0}},
        headers=hdr,
    )
    assert pending.status_code == 200
    assert pending.json()["status"] == "pending_approval"
    appr_id = pending.json()["approval_id"]

    # Supervisor/Admin approves -> executes MCP tool
    approved = client.post(
        f"/api/v1/approvals/{appr_id}",
        json={"approved": True, "reason": "Verified loyalty credit"},
        headers=hdr,
    )
    assert approved.status_code == 200
    assert "Approved and executed MCP tool" in approved.json()["reply"]
