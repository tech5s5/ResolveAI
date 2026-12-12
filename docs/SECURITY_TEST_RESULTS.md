# ResolveAI — Security Test Results (Phase 2)

Verification Date: 2026-12-11  
Scope: Multi-Tenant Isolation, PostgreSQL RLS, Authentication & RBAC, Approval & Financial Atomicity, MCP Tool Security, Webhook Validation, and Production Fail-Safe Controls.

---

## Summary

- **Automated Security & Hardening Tests:** Executed via `pytest tests/ -m "not requires_index" -v` (`47 passed, 0 failed`) including live PostgreSQL 16 (`resolveai_app` non-superuser role) and Redis 7 (`localhost:6379`).
- **Live Stack Verification:** Verified against `http://localhost:8080` (Nginx + FastAPI + PostgreSQL 16 + Redis 7).
- **Critical & High-Severity Issues Discovered and Fixed:** **6** (all fixed and regression-tested).

---

## 1. Security Vulnerabilities Discovered & Fixed in Phase 2

| ID | Severity | Vulnerability / Defect Discovered | Root Cause & Fix | Verification Status |
|---|---|---|---|---|
| SEC-01 | **High** | Cross-tenant `thread_id` hijacking & client-controlled org context | `MultiAgentOrchestrator` did not reject reuse of another org's `thread_id` or namespace LangGraph checkpoints. Fixed by rejecting mismatched `Conversation.organization_id` (`PermissionError` -> `403`) and namespacing checkpoint IDs as `f"{organization_id}:{thread_id}"`. | **PASS** (`test_cross_tenant_thread_hijacking_and_org_header_override_blocked`) |
| SEC-02 | **High** | Concurrent refund approvals & negative / over-refund amounts | Two concurrent approval calls could both inspect `status='pending'` and execute a refund twice; `amount <= 0` or cumulative refunds exceeding `order.amount` were not blocked atomically. Fixed with row locking (`SELECT ... FOR UPDATE`), cumulative refund cap check (`already_allocated + amount <= order.amount`), and atomic `UPDATE approval_requests ... WHERE id=:id AND status='pending'` (`rowcount == 1`). | **PASS** (`test_refund_cannot_exceed_order_total_or_be_negative_or_duplicated`, `test_concurrent_refund_approvals_execute_at_most_once`) |
| SEC-03 | **High** | Production Redis unavailability silently fell back to in-memory state | Rate limiting and JTI token revocation fell back to local memory even in production. Fixed via `require_redis=True` (`RedisUnavailableError` -> HTTP `503`), failing closed whenever Redis is down in production mode. | **PASS** (`test_production_redis_fails_closed_never_falls_back_to_memory`) |
| SEC-04 | **High** | Email verification tokens lacked expiration enforcement | `User` stored no expiry timestamp on email verification tokens. Added `email_verification_expires_at` (`+24h`) and enforced expiry checks in `verify_email()`. | **PASS** (`test_expired_verification_and_reset_tokens_and_role_matrix`) |
| SEC-05 | **Medium** | PostgreSQL RLS app role (`resolveai_app`) auth/audit GUC mismatch & post-commit `refresh()` leak | `login()` set `organization_id=None` GUC before resolving membership, `logout()`/`verify_email()`/`password_reset()` missed `user_id` GUC for self `audit_logs`, and post-commit `session.refresh()` executed outside `SET LOCAL` transaction scope. Fixed via migration `0002_rls_audit_self_policy`, `auth/service.py` GUC updates, and `session.flush()` replacing `session.refresh()`. | **PASS** (`test_postgres_app_role_e2e_auth_customers_kb_and_reset`, Browser E2E login/logout/customer/KB) |
| SEC-06 | **Medium** | Tenant `refund_approval_cap` and `knowledge_base_id` ownership bypass | Graph ignored per-org `Organization.refund_approval_cap`, and `/query` did not validate `knowledge_base_id` belonged to `auth.organization_id`. Fixed both checks (`404` for foreign `knowledge_base_id`, `state["refund_approval_cap"]` from org DB record). | **PASS** (`test_cross_tenant_data_kb_memory_and_mcp_isolation`, `agent/multi_agent.py`) |

---

## 2. Detailed Security Test Record

### 2.1 Multi-Tenant Isolation & PostgreSQL Row-Level Security (RLS)

| Test Case | Command / Procedure | Result | Evidence | Remaining Risk |
|---|---|---|---|---|
| Non-superuser RLS role enforcement (`resolveai_app`) | `pytest tests/test_postgres_rls_and_redis_prod.py::test_postgres_rls_enforced_for_app_role` | **PASS** | Verified `rolsuper=False, rolbypassrls=False`; empty GUC returns `0` customers; Org A sees only Org A; `INSERT` for Org B under Org A GUC raises `ProgrammingError` | Ensure prod DB connection uses `resolveai_app`, not owner/superuser role |
| Cross-tenant API isolation (Customers, KB, Docs, Memories, MCP, Approvals) | `pytest tests/test_multitenancy_isolation.py::test_cross_tenant_data_kb_memory_and_mcp_isolation` | **PASS** | Org B requests targeting Org A resources return `404` / empty or `403` | None identified |
| Cross-tenant thread hijacking & header spoofing (`X-Organization-Id`) | `pytest tests/test_postgres_rls_and_redis_prod.py::test_cross_tenant_thread_hijacking_and_org_header_override_blocked` | **PASS** | Org B reusing Org A `thread_id` receives `403`; spoofed `X-Organization-Id` header still returns Org B | None identified |
| Organization switching isolation | `pytest tests/test_multitenancy_isolation.py::test_organization_switching_for_multi_org_user` | **PASS** | Switching to unauthorized org returns `403`; authorized switch rotates JWT `org_id` & revokes old JTI | None identified |
| Redis tenant cache boundary | `pytest tests/test_postgres_rls_and_redis_prod.py::test_postgres_and_redis_health_and_connection_recovery` | **PASS** | Cache keys namespace as `cache:tenant:{org_id}:{key}`; `org-1` and `org-2` isolated on live Redis 7 | None identified |
| End-to-end API under PostgreSQL `resolveai_app` RLS | `pytest tests/test_postgres_rls_and_redis_prod.py::test_postgres_app_role_e2e_auth_customers_kb_and_reset` | **PASS** | Register -> verify email -> create customer (`201`) -> create KB (`201`) -> logout (`200`) -> login (`200`) -> password reset confirm (`200`) under live PostgreSQL RLS | None identified |

### 2.2 Authentication, Sessions, Rate Limiting & RBAC

| Test Case | Command / Procedure | Result | Evidence | Remaining Risk |
|---|---|---|---|---|
| Invalid credentials, disabled/expired JWT, refresh rotation & replay detection | `pytest tests/test_auth_and_rbac.py` | **PASS** | Invalid login `401`; expired JWT `401`; replaying rotated refresh token returns `401` and revokes all user sessions | Keep `JWT_SECRET_KEY` secret and ≥32 bytes |
| Expired email verification & password reset tokens | `pytest tests/test_financial_and_auth_hardening.py::test_expired_verification_and_reset_tokens_and_role_matrix` | **PASS** | Expired tokens return HTTP `400` and leave `is_email_verified=False` | None identified |
| Full role matrix (`org_admin`, `supervisor`, `support_agent`) & privilege escalation prevention | `pytest tests/test_auth_and_rbac.py` + `tests/test_financial_and_auth_hardening.py` | **PASS** | `support_agent` denied `analytics:read`, `approval:decide`, `kb:manage`, `integration:manage`, `team:invite` (`403`); `supervisor` denied `org:settings` & `team:invite` (`403`); non-super-admin cannot assign `super_admin` (`403`) | Test `super_admin` seeded endpoints if custom platform console routes are added later |
| Multi-worker Redis distributed rate limiting | `rag_and_worker_verify.py::run_multiworker_redis_ratelimit_test` | **PASS** | Two independent `RedisStore` instances (`limit=4`) against live Redis 7 allowed exactly 4 alternating calls and blocked calls 5 and 6 | Rate-limit key relies on client IP / proxy `X-Forwarded-For` |
| Production fail-closed Redis on outage | `pytest tests/test_postgres_rls_and_redis_prod.py::test_production_redis_fails_closed_never_falls_back_to_memory` | **PASS** | Missing/unreachable Redis raises `RedisUnavailableError` on init and returns HTTP `503` at runtime | Monitor Redis availability alerting in prod |

### 2.3 Financial Operations, Approvals & LangGraph Checkpoint Recovery

| Test Case | Command / Procedure | Result | Evidence | Remaining Risk |
|---|---|---|---|---|
| Refund exceeding order total, `amount <= 0`, duplicate refund | `pytest tests/test_financial_and_auth_hardening.py::test_refund_cannot_exceed_order_total_or_be_negative_or_duplicated` | **PASS** | `amount > order.amount` and `amount <= 0` rejected; same idempotency key reuses single `Refund` row | Ensure gateway/payment provider downstream calls stay idempotent |
| Concurrent refund approvals (at-most-once execution) | `pytest tests/test_financial_and_auth_hardening.py::test_concurrent_refund_approvals_execute_at_most_once` | **PASS** | Simultaneous approval submissions execute refund exactly once; losing request gets `409 Conflict` | SQLite concurrency is weaker than Postgres `FOR UPDATE`, but PostgreSQL enforces row locks |
| Expired, rejected, unauthorized, replayed & cross-tenant approvals | `pytest tests/test_approvals_and_mcp.py` + `test_cross_tenant_approval_and_duplicate_cancellation` | **PASS** | Rejected `409` on replay; expired fails & marks `expired`; `support_agent` gets `403`; Org B gets `404` | None identified |
| Duplicate order cancellation & workflow recovery across restart | `pytest tests/test_financial_and_auth_hardening.py` + `tests/test_agent_restart_resume.py` | **PASS** | Second cancel rejects cleanly; LangGraph `SqliteSaver` checkpoint resumes interrupted approval after simulated restart | In multi-replica API containers, switch `checkpoints_db` from local SQLite file to shared volume or PostgresSaver |

### 2.4 MCP, Webhook & Telemetry Hygiene

| Test Case | Command / Procedure | Result | Evidence | Remaining Risk |
|---|---|---|---|---|
| Forbidden MCP tools (`shell`, `raw_sql`), JSON schema validation, sensitive tool approval gate | `pytest tests/test_approvals_and_mcp.py::test_mcp_security_schema_validation_and_approval_gate` | **PASS** | `run_shell` rejected (`MCPSecurityError` / `403`); invalid schema rejected (`422`); sensitive tool creates pending `Approval` before executing | Downstream MCP server SSRF allowlisting should be enforced in network policies |
| WhatsApp invalid signature (`403`) & duplicate `message_id` | `pytest tests/test_whatsapp_and_voice.py` | **PASS** | Invalid `X-Hub-Signature-256` rejected (`403`); duplicate `wamid` ignored cleanly | Configure `WHATSAPP_APP_SECRET` in production `.env` |
| PII & secret redaction in OTel spans / audit logs | `pytest tests/test_memory_eval_obs_perf.py::test_analytics_evaluations_observability_and_scrubbing` | **PASS** | Passwords/API keys/tokens scrubbed from telemetry span attributes | Enforce automated log scanning in CI if new span fields are added |
