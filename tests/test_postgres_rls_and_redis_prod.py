from __future__ import annotations

import os
import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.exc import ProgrammingError

from resolveai.db.models import Customer, Organization
from resolveai.db.redis_store import RedisStore, RedisUnavailableError
from resolveai.db.session import build_db_session_factory, check_database_health, set_tenant_context
from tests.enterprise_fixtures import auth_headers, build_test_app, register_org

PG_APP_URL = os.environ.get(
    "TEST_POSTGRES_APP_URL",
    "postgresql+psycopg://resolveai_app:resolveai_app_pass@localhost:5432/resolveai",
)
PG_OWNER_URL = os.environ.get(
    "TEST_POSTGRES_OWNER_URL",
    "postgresql+psycopg://resolveai:resolveai_dev@localhost:5432/resolveai",
)


@pytest.mark.requires_postgres
def test_postgres_rls_enforced_for_app_role():
    app_sf = build_db_session_factory(PG_APP_URL, create_tables=False)
    owner_sf = build_db_session_factory(PG_OWNER_URL, create_tables=False)

    # Confirm app role is NOT a superuser and does NOT bypass RLS
    with app_sf() as s:
        row = s.execute(
            text("SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user")
        ).fetchone()
        assert row is not None
        assert row[0] is False, "Application DB role must not be a superuser"
        assert row[1] is False, "Application DB role must not have BYPASSRLS"

    org_a_id = str(uuid.uuid4())
    org_b_id = str(uuid.uuid4())
    email_a = f"rls-a-{uuid.uuid4().hex[:6]}@example.com"
    email_b = f"rls-b-{uuid.uuid4().hex[:6]}@example.com"

    with owner_sf() as s:
        s.add(Organization(id=org_a_id, name="RLS Org A", slug=f"rls-a-{org_a_id[:8]}"))
        s.add(Organization(id=org_b_id, name="RLS Org B", slug=f"rls-b-{org_b_id[:8]}"))
        s.flush()
        s.add(Customer(organization_id=org_a_id, name="Alice A", email=email_a))
        s.add(Customer(organization_id=org_b_id, name="Bob B", email=email_b))
        s.commit()

    try:
        # 1. With no tenant context, app role sees zero customers
        with app_sf() as s:
            set_tenant_context(s, None, is_super_admin=False)
            cnt = s.execute(text("SELECT count(*) FROM customers")).scalar()
            assert cnt == 0

        # 2. With Org A context, app role sees ONLY Alice A, never Bob B
        with app_sf() as s:
            set_tenant_context(s, org_a_id)
            emails = [r[0] for r in s.execute(text("SELECT email FROM customers")).fetchall()]
            assert email_a in emails
            assert email_b not in emails

            # 3. Attempting to INSERT a row for Org B under Org A context fails RLS WITH CHECK
            with pytest.raises(ProgrammingError):
                s.execute(
                    text("INSERT INTO customers (organization_id, name, email) VALUES (:oid, 'Sneaky', :em)"),
                    {"oid": org_b_id, "em": f"sneaky-{uuid.uuid4().hex[:6]}@example.com"},
                )
    finally:
        with owner_sf() as s:
            s.execute(text("DELETE FROM customers WHERE organization_id IN (:a, :b)"), {"a": org_a_id, "b": org_b_id})
            s.execute(text("DELETE FROM organizations WHERE id IN (:a, :b)"), {"a": org_a_id, "b": org_b_id})
            s.commit()


@pytest.mark.requires_postgres
def test_postgres_and_redis_health_and_connection_recovery():
    good_sf = build_db_session_factory(PG_APP_URL, create_tables=False)
    assert check_database_health(good_sf) is True

    bad_sf = build_db_session_factory("postgresql+psycopg://invalid:bad@127.0.0.1:59998/missing", create_tables=False)
    assert check_database_health(bad_sf) is False

    # Real Redis connection works
    r_store = RedisStore("redis://localhost:6379/0", require_redis=True)
    assert r_store.ping() is True
    assert r_store.backend_name == "redis"

    # Tenant-isolated cache keys
    r_store.set_cache("org-1", "settings", "alpha", ttl_seconds=30)
    r_store.set_cache("org-2", "settings", "beta", ttl_seconds=30)
    assert r_store.get_cache("org-1", "settings") == "alpha"
    assert r_store.get_cache("org-2", "settings") == "beta"


def test_production_redis_fails_closed_never_falls_back_to_memory(tmp_path):
    with pytest.raises(RedisUnavailableError):
        RedisStore(None, require_redis=True)

    with pytest.raises(RedisUnavailableError):
        RedisStore("redis://127.0.0.1:59999/0", require_redis=True)

    # Simulate runtime Redis outage in production mode -> HTTP 503
    client, container, _llm = build_test_app(tmp_path)
    org = register_org(client, "Prod FailSafe", "admin@prodfail.com")
    hdr = auth_headers(org["access_token"])

    container.redis_store.require_redis = True
    container.redis_store._client = None
    container.redis_store.backend_name = "memory"

    resp = client.get("/api/v1/conversations", headers=hdr)
    assert resp.status_code == 503


def test_cross_tenant_thread_hijacking_and_org_header_override_blocked(tmp_path):
    client, _container, llm = build_test_app(tmp_path)
    org_a = register_org(client, "Tenant A", "a@tenanta.com")
    org_b = register_org(client, "Tenant B", "b@tenantb.com")

    llm.queue('{"intent": "escalate", "order_id": null, "amount": null, "reason": "help", "confidence": 0.9, "missing_field": null}')
    c_a = client.post(
        "/api/v1/chat",
        json={"message": "Need help", "thread_id": "shared-secret-thread-99"},
        headers=auth_headers(org_a["access_token"]),
    )
    assert c_a.status_code == 200

    # Org B tries to hijack Org A's thread_id
    c_b = client.post(
        "/api/v1/chat",
        json={"message": "Inject into A thread", "thread_id": "shared-secret-thread-99"},
        headers=auth_headers(org_b["access_token"]),
    )
    assert c_b.status_code == 403

    # Client-supplied X-Organization-Id header cannot override JWT tenant
    hdr_b_spoof = {**auth_headers(org_b["access_token"]), "X-Organization-Id": org_a["organization"]["id"]}
    org_resp = client.get("/api/v1/organizations/current", headers=hdr_b_spoof)
    assert org_resp.status_code == 200
    assert org_resp.json()["id"] == org_b["organization"]["id"]


@pytest.mark.requires_postgres
def test_postgres_app_role_e2e_auth_customers_kb_and_reset(tmp_path):
    """Verify full API lifecycle under non-superuser PostgreSQL RLS role (`resolveai_app`)."""
    from fastapi.testclient import TestClient

    from resolveai.api.main import build_container, create_app
    from resolveai.config import EnvironmentSettings, load_config
    from tests.enterprise_fixtures import DeterministicFakeEmbeddingService

    base_cfg = load_config()
    cfg = base_cfg.model_copy(
        update={
            "paths": base_cfg.paths.model_copy(
                update={
                    "checkpoints_db": tmp_path / "pg_checkpoints.db",
                    "vectorstore_dir": tmp_path / "pg_chroma",
                    "processed_chunks": tmp_path / "missing_chunks.jsonl",
                    "llm_cache": tmp_path / "llm_cache.json",
                }
            )
        }
    )
    settings = EnvironmentSettings(
        database_url=PG_APP_URL,
        redis_url="redis://localhost:6379/0",
        jwt_secret_key="pg-e2e-jwt-secret-key-at-least-32-bytes",
        encryption_key="pg-e2e-encryption-key-material-32bytes",
        resolveai_env="development",
    )
    app_sf = build_db_session_factory(PG_APP_URL, create_tables=False)
    owner_sf = build_db_session_factory(PG_OWNER_URL, create_tables=False)
    container = build_container(
        config=cfg,
        settings=settings,
        session_factory=app_sf,
        redis_store=RedisStore("redis://localhost:6379/0", require_redis=True),
        seed_demo_orders=False,
    )
    container.retrieval_service.embedding_service = DeterministicFakeEmbeddingService()
    container.retrieval_service.semantic.embedding_service = container.retrieval_service.embedding_service

    client = TestClient(create_app(config=cfg, settings=settings, container=container))
    unique = uuid.uuid4().hex[:8]
    email = f"pg-e2e-{unique}@example.com"
    org_id = None
    user_id = None

    try:
        reg = register_org(client, f"PG E2E Org {unique}", email)
        org_id = reg["organization"]["id"]
        user_id = reg["user"]["id"]
        hdr = auth_headers(reg["access_token"])

        # Email verification writes NULL-org user audit log -> must satisfy audit_logs RLS
        ver = client.post("/api/v1/auth/verify-email", json={"token": reg["verification_token"]})
        assert ver.status_code == 200, ver.text

        # Customer create (tests no post-commit session.refresh failure under RLS)
        cust = client.post(
            "/api/v1/customers",
            json={"name": "PG Customer", "email": f"cust-{unique}@example.com"},
            headers=hdr,
        )
        assert cust.status_code == 201, cust.text

        # Custom KnowledgeBase create (tests no post-commit session.refresh failure under RLS)
        kb = client.post(
            "/api/v1/knowledge-bases",
            json={"name": "PG Custom KB", "description": "RLS test KB"},
            headers=hdr,
        )
        assert kb.status_code == 201, kb.text

        # Logout (revokes JTI & writes audit log under RLS)
        out = client.post("/api/v1/auth/logout", json={"refresh_token": reg["refresh_token"]}, headers=hdr)
        assert out.status_code == 200, out.text

        # Re-login (sets active_org_id GUC before issuing session & audit log)
        rel = client.post("/api/v1/auth/login", json={"email": email, "password": "StrongPass123!"})
        assert rel.status_code == 200, rel.text

        # Password reset request + confirm under RLS
        reset_req = client.post("/api/v1/auth/password-reset/request", json={"email": email})
        assert reset_req.status_code == 200, reset_req.text
        reset_tok = reset_req.json().get("dev_reset_token")
        assert reset_tok
        reset_conf = client.post(
            "/api/v1/auth/password-reset/confirm",
            json={"token": reset_tok, "new_password": "NewStrongPassword123!"},
        )
        assert reset_conf.status_code == 200, reset_conf.text
    finally:
        container.close()
        if org_id or user_id:
            with owner_sf() as s:
                for tbl in ("audit_logs", "documents", "knowledge_bases", "ai_agents", "customers", "user_sessions", "organization_memberships"):
                    if org_id:
                        s.execute(text(f"DELETE FROM {tbl} WHERE organization_id = :oid"), {"oid": org_id})
                if user_id:
                    s.execute(text("DELETE FROM audit_logs WHERE actor_user_id = :uid"), {"uid": user_id})
                    s.execute(text("DELETE FROM user_sessions WHERE user_id = :uid"), {"uid": user_id})
                    s.execute(text("DELETE FROM users WHERE id = :uid"), {"uid": user_id})
                if org_id:
                    s.execute(text("DELETE FROM organizations WHERE id = :oid"), {"oid": org_id})
                s.commit()


def test_unconfigured_llm_returns_503_not_500(tmp_path):
    from fastapi.testclient import TestClient

    from resolveai.api.main import build_container, create_app
    from resolveai.config import EnvironmentSettings, load_config
    from resolveai.llm.client import LLMClient

    base_cfg = load_config()
    cfg = base_cfg.model_copy(
        update={
            "paths": base_cfg.paths.model_copy(
                update={
                    "orders_db": tmp_path / "llm503.db",
                    "checkpoints_db": tmp_path / "llm503_ckpt.db",
                    "vectorstore_dir": tmp_path / "llm503_chroma",
                    "processed_chunks": tmp_path / "missing_chunks.jsonl",
                    "llm_cache": tmp_path / "llm_cache.json",
                }
            )
        }
    )
    settings = EnvironmentSettings(
        database_url=f"sqlite:///{tmp_path / 'llm503.db'}",
        jwt_secret_key="test-jwt-secret-key-at-least-32-bytes-long",
        encryption_key="test-encryption-key-material-32bytes",
        groq_api_key=None,
        gemini_api_key=None,
    )
    real_llm_no_keys = LLMClient(cfg, settings)
    sf = build_db_session_factory(settings.database_url, create_tables=True)
    container = build_container(
        config=cfg,
        settings=settings,
        session_factory=sf,
        redis_store=RedisStore(None),
        llm_client=real_llm_no_keys,
        seed_demo_orders=False,
    )
    client = TestClient(create_app(config=cfg, settings=settings, container=container))
    org = register_org(client, "NoLLM Org", "nollm@example.com")
    hdr = auth_headers(org["access_token"])

    conv = client.post("/api/v1/conversations", json={"subject": "Test"}, headers=hdr)
    assert conv.status_code == 201
    cid = conv.json()["conversation_id"]

    msg = client.post(f"/api/v1/conversations/{cid}/messages", json={"content": "Hello", "sender_type": "customer"}, headers=hdr)
    assert msg.status_code == 503
    assert msg.json()["code"] == "llm_unavailable"

    chat = client.post("/api/v1/chat", json={"message": "Hello"}, headers=hdr)
    assert chat.status_code == 503
    assert chat.json()["code"] == "llm_unavailable"

    qry_empty = client.post("/api/v1/query", json={"query": "Refund policy"}, headers=hdr)
    assert qry_empty.status_code == 200
    assert qry_empty.json().get("citations", []) == []

    # When a matching KB doc exists so retrieval passes, unconfigured LLM returns 503
    from tests.enterprise_fixtures import DeterministicFakeEmbeddingService, DeterministicFakeReranker

    container.retrieval_service.embedding_service = DeterministicFakeEmbeddingService()
    container.retrieval_service.semantic.embedding_service = container.retrieval_service.embedding_service
    container.retrieval_service.reranker = DeterministicFakeReranker()
    ing = client.post(
        "/api/v1/knowledge-bases/documents",
        json={"title": "Refund Doc", "content": "Refund policy allows 30 days return."},
        headers=hdr,
    )
    assert ing.status_code == 201
    qry = client.post("/api/v1/query", json={"query": "Refund policy"}, headers=hdr)
    assert qry.status_code == 503
    assert qry.json()["code"] == "llm_unavailable"
