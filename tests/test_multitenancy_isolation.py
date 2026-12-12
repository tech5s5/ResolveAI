from __future__ import annotations

from tests.enterprise_fixtures import auth_headers, build_test_app, register_org


def test_cross_tenant_data_kb_memory_and_mcp_isolation(tmp_path):
    client, _container, llm = build_test_app(tmp_path)
    org_a = register_org(client, "Alpha Co", "alpha@alpha.com")
    org_b = register_org(client, "Beta Co", "beta@beta.com")
    hdr_a = auth_headers(org_a["access_token"])
    hdr_b = auth_headers(org_b["access_token"])

    # 1. Cross-tenant conversation isolation
    conv_a = client.post(
        "/api/v1/conversations",
        json={"subject": "Alpha Secret Issue", "customer_email": "alice@client.com"},
        headers=hdr_a,
    )
    assert conv_a.status_code == 201
    conv_a_id = conv_a.json()["conversation_id"]

    # Org B cannot see or access Org A's conversation
    list_b = client.get("/api/v1/conversations", headers=hdr_b).json()
    assert all(c["id"] != conv_a_id for c in list_b)
    assert client.get(f"/api/v1/conversations/{conv_a_id}", headers=hdr_b).status_code == 404

    # 2. Cross-tenant knowledge base retrieval isolation
    doc_a = client.post(
        "/api/v1/knowledge-bases/documents",
        json={
            "title": "Alpha Secret Refund Rule",
            "category": "policy",
            "intent": "secret_policy",
            "content": "Alpha Co gives 99 day VIP warranty replacement.",
        },
        headers=hdr_a,
    )
    assert doc_a.status_code == 201

    doc_b = client.post(
        "/api/v1/knowledge-bases/documents",
        json={
            "title": "Beta Standard Rule",
            "category": "policy",
            "intent": "standard_policy",
            "content": "Beta Co gives 14 day standard returns.",
        },
        headers=hdr_b,
    )
    assert doc_b.status_code == 201

    llm.queue("Beta Co gives 14 day standard returns.\n\nSources: [doc]")
    q_b = client.post(
        "/api/v1/query",
        json={"query": "What is the 99 day VIP warranty policy?", "mode": "hybrid", "use_reranker": True},
        headers=hdr_b,
    )
    assert q_b.status_code == 200
    retrieved_texts_b = " ".join(c["text"] for c in q_b.json()["retrieved_chunks"])
    assert "Alpha Co" not in retrieved_texts_b
    assert "99 day VIP" not in retrieved_texts_b

    # 3. Cross-tenant customer memory isolation
    cust_a = client.post(
        "/api/v1/customers",
        json={"name": "Alice Alpha", "email": "alice@alpha-cust.com"},
        headers=hdr_a,
    ).json()
    mem_a = client.post(
        f"/api/v1/customers/{cust_a['id']}/memories",
        json={"memory_type": "preference", "content": "Prefers express courier", "summary": "Prefers express courier"},
        headers=hdr_a,
    )
    assert mem_a.status_code == 201
    mem_a_id = mem_a.json()["id"]

    # Org B cannot view customer or edit/delete Org A's memory
    assert client.get(f"/api/v1/customers/{cust_a['id']}", headers=hdr_b).status_code == 404
    assert client.patch(f"/api/v1/customers/{cust_a['id']}/memories/{mem_a_id}", json={"summary": "hacked"}, headers=hdr_b).status_code == 404
    assert client.delete(f"/api/v1/customers/{cust_a['id']}/memories/{mem_a_id}", headers=hdr_b).status_code == 404

    # 4. Cross-tenant MCP integration execution isolation
    int_a = client.post(
        "/api/v1/integrations",
        json={
            "name": "Alpha CRM",
            "connector_type": "crm",
            "tools_schema": [{"name": "get_vip_tier", "parameters": {"type": "object", "properties": {"email": {"type": "string"}}, "required": ["email"]}}],
        },
        headers=hdr_a,
    )
    assert int_a.status_code == 201
    int_a_id = int_a.json()["id"]

    cross_exec = client.post(
        f"/api/v1/integrations/{int_a_id}/execute",
        json={"tool_name": "get_vip_tier", "arguments": {"email": "x@y.com"}},
        headers=hdr_b,
    )
    assert cross_exec.status_code == 404


def test_organization_switching_for_multi_org_user(tmp_path):
    client, _container, _llm = build_test_app(tmp_path)
    org1 = register_org(client, "Org One", "shared@user.com", "MultiPass123!")
    org2 = register_org(client, "Org Two", "owner2@orgtwo.com", "OwnerPass123!")

    # Org Two invites shared@user.com as supervisor
    inv = client.post(
        "/api/v1/organizations/current/invitations",
        json={"email": "shared@user.com", "role_name": "supervisor"},
        headers=auth_headers(org2["access_token"]),
    )
    assert inv.status_code == 201
    client.post(
        "/api/v1/organizations/invitations/accept",
        json={"token": inv.json()["invite_token"], "full_name": "Shared User", "password": "MultiPass123!"},
    )

    # Switch from Org One -> Org Two
    switched = client.post(
        "/api/v1/auth/switch-organization",
        json={"organization_id": org2["organization"]["id"]},
        headers=auth_headers(org1["access_token"]),
    )
    assert switched.status_code == 200
    assert switched.json()["organization"]["id"] == org2["organization"]["id"]
    assert switched.json()["role"] == "supervisor"

    # Old token from Org One was revoked on switch
    assert client.get("/api/v1/auth/me", headers=auth_headers(org1["access_token"])).status_code == 401
