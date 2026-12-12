from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor

from resolveai.db.rls import TENANT_SCOPED_TABLES, build_rls_statements
from resolveai.db.session import check_database_health
from resolveai.observability.telemetry import scrub_span_value
from tests.enterprise_fixtures import auth_headers, build_test_app, register_org


def test_analytics_evaluations_observability_and_scrubbing(tmp_path):
    client, container, llm = build_test_app(tmp_path)
    org = register_org(client, "Eval Corp", "admin@eval.com")
    hdr = auth_headers(org["access_token"])

    # Run a chat turn to generate real analytics & telemetry
    llm.queue(json.dumps({"intent": "escalate", "order_id": None, "amount": None, "reason": "urgent legal issue", "confidence": 0.98, "missing_field": None}))
    chat = client.post("/api/v1/chat", json={"message": "I need a human specialist immediately"}, headers=hdr)
    assert chat.status_code == 200
    assert chat.json()["escalated"] is True

    # Real analytics reflect the escalated conversation
    analytics = client.get("/api/v1/analytics/overview", headers=hdr).json()
    assert analytics["total_conversations"] == 1
    assert analytics["escalated_conversations"] == 1
    assert analytics["active_ai_agents"] == 6

    # Evaluation dataset + run + human review
    ds = client.post(
        "/api/v1/evaluations/datasets",
        json={
            "name": "Core Eval Set",
            "items": [
                {
                    "scenario_name": "refund_window",
                    "question": "What is the refund window?",
                    "expected_answer": "30 days full refund",
                    "actual_answer": "We offer a 30 days full refund on eligible orders.",
                    "expected_tool": "kb_search",
                    "used_tools": ["kb_search"],
                    "expected_citations": ["doc-1"],
                }
            ],
        },
        headers=hdr,
    )
    assert ds.status_code == 201
    ds_id = ds.json()["id"]

    run = client.post(
        "/api/v1/evaluations/runs",
        json={"dataset_id": ds_id, "name": "Run 1", "prompt_version": "v1.0"},
        headers=hdr,
    )
    assert run.status_code == 201
    run_id = run.json()["run_id"]

    results = client.get(f"/api/v1/evaluations/runs/{run_id}/results", headers=hdr).json()
    assert len(results) == 1
    rev = client.patch(
        f"/api/v1/evaluations/results/{results[0]['id']}",
        json={"human_reviewed": True, "human_notes": "Verified accurate"},
        headers=hdr,
    )
    assert rev.status_code == 200
    assert rev.json()["human_reviewed"] is True

    # Observability summary & PII scrubbing
    obs = client.get("/api/v1/observability/summary", headers=hdr).json()
    assert obs["total_executions"] >= 1
    assert scrub_span_value("api_key", "sk-secret-123") == "[REDACTED]"
    assert scrub_span_value("note", "User email is alice@example.com") == "User email is [REDACTED_EMAIL]"
    assert check_database_health(container.session_factory) is True


def test_rls_policy_generation_covers_all_tenant_tables():
    stmts = "\n".join(build_rls_statements())
    for tbl in TENANT_SCOPED_TABLES:
        assert "ENABLE ROW LEVEL SECURITY" in stmts
        assert f"tenant_isolation_{tbl}" in stmts


def test_concurrent_conversations_multi_tenant(tmp_path):
    client, _container, llm = build_test_app(tmp_path)
    org_a = register_org(client, "Conc A", "a@conc.com")
    org_b = register_org(client, "Conc B", "b@conc.com")
    hdr_a = auth_headers(org_a["access_token"])
    hdr_b = auth_headers(org_b["access_token"])

    for _ in range(12):
        llm.queue(json.dumps({"intent": "escalate", "order_id": None, "amount": None, "reason": "concurrent check", "confidence": 0.9, "missing_field": None}))

    def send_msg(idx: int) -> int:
        hdr = hdr_a if idx % 2 == 0 else hdr_b
        r = client.post("/api/v1/chat", json={"message": f"Help request {idx}"}, headers=hdr)
        return r.status_code

    with ThreadPoolExecutor(max_workers=6) as pool:
        statuses = list(pool.map(send_msg, range(10)))

    assert all(code == 200 for code in statuses)
    convs_a = client.get("/api/v1/conversations", headers=hdr_a).json()
    convs_b = client.get("/api/v1/conversations", headers=hdr_b).json()
    assert len(convs_a) == 5
    assert len(convs_b) == 5
