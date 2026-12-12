# ResolveAI — Phase 2 Production Verification Report

Verification Date: 2026-12-11  
Target Environment: Docker Compose (`postgres:16-alpine`, `redis:7-alpine`, `crew-api`, `nginx:1.27-alpine`) on Windows / WSL2 + local `.venv` Python 3.10.0  

---

## Summary Matrix

| Area | Status | Notes |
|---|---|---|
| 1. Docker Compose Stack & Alembic Migrations | **PASS** | `resolveai-postgres`, `resolveai-redis`, `resolveai-api`, `resolveai-nginx` running & healthy; `0001_initial_resolveai` and `0002_rls_audit_self_policy` applied cleanly |
| 2. Clean Imports & PostgreSQL Failure / Recovery | **PASS** | Zero import-time side effects; `/health` transitions `ok -> degraded (database: error) -> ok` when `postgres` stops & recovers |
| 3. Full Automated Pytest + PostgreSQL RLS + Redis Suite | **PASS (47/47 selected)** | `47 passed, 1 deselected in 69.38s` (`-m "not requires_index"`) + Ruff lint clean + `node --check` clean |
| 4. RAG & Multi-Agent Evaluation | **PARTIAL (PASS on 300-row Bitext sample; full 122k CPU index stopped at 32k)** | Hybrid + CrossEncoder improved Bitext Hit@5 from `0.4333` (`semantic`) -> `0.6667` (`hybrid`) -> `0.8000` (`hybrid+rerank`) with `0` cross-tenant leaks; `test_kb_question_returns_grounded_answer` (`requires_index`) deselected |
| 5. Frontend End-to-End Verification (`http://localhost:8080`) | **PASS** | All 12 navigation views, auth flows, Customer/KB/Inbox/Team workflows, theme toggle, responsive `390x844` layout, SSE `Live SSE`, and `503` unconfigured-LLM error verified with `0` JS console errors |
| 6. External Credentials (Groq, Gemini, OpenAI STT/TTS, Meta WhatsApp) | **NOT CONFIGURED / BLOCKED** | `.env` has empty `GROQ_API_KEY`, `GEMINI_API_KEY`, `OPENAI_API_KEY`, `WHATSAPP_*` — live vendor API calls cannot execute in this environment |

---

## 1. Deployment & Infrastructure Verification

### 1.1 Docker Compose Build, Startup Order & Container Health
- **Command:** `docker compose -f D:\crew\docker-compose.yml up --build -d --force-recreate api nginx`
- **Status:** **PASS**
- **Actual Result & Evidence:**
  - Startup order verified: `postgres` (`Healthy`) & `redis` (`Healthy`) -> `api` (`alembic upgrade head` -> `uvicorn` -> `Healthy`) -> `nginx` (`Started`, `Healthy`).
  - Container status (`docker compose -f D:\crew\docker-compose.yml ps`):
    - `resolveai-postgres`: `postgres:16-alpine` (`Up ... (healthy)`, `0.0.0.0:5432->5432/tcp`)
    - `resolveai-redis`: `redis:7-alpine` (`Up ... (healthy)`, `0.0.0.0:6379->6379/tcp`)
    - `resolveai-api`: `crew-api` (`Up ... (healthy)`, `0.0.0.0:8000->8000/tcp`)
    - `resolveai-nginx`: `nginx:1.27-alpine` (`Up ... (healthy)`, `0.0.0.0:8080->80/tcp`)
  - Alembic container startup logs:
    - `Running upgrade 0001_initial_resolveai -> 0002_rls_audit_self_policy, Update PostgreSQL RLS policy on audit_logs to support self null-org auth events.`
    - `Connected to Redis at redis://redis:6379/0`
    - `ResolveAI container initialized (env=development, cache=redis)`
  - Reverse proxy probes (`curl.exe -sS http://localhost:8080/health` and `/api/v1/health`):
    - `{"status":"ok","app":"ResolveAI","full_name":"ResolveAI Enterprise Agent Platform","tagline":"Don't just answer. Resolve.","version":"1.0.0","database":"ok","redis":"redis"}`
- **Remaining Risk:** Local `.env` runs with `RESOLVEAI_ENV=development` (matching `.env.example`); production deployments must set `RESOLVEAI_ENV=production`, strong `JWT_SECRET_KEY`/`ENCRYPTION_KEY`, and TLS termination in front of Nginx.

### 1.2 Startup Defect Discovered & Fixed (`orders/seed.py`)
- **Defect Discovered:** Initial `resolveai-api` container startup exited with code `3` due to `sqlalchemy.exc.ProgrammingError: (psycopg.errors.InsufficientPrivilege) new row violates row-level security policy for table "customers"`. `AgentRuntime.__init__()` unconditionally called `seed_database(sf, cfg)` with `organization_id=None` under non-superuser `resolveai_app`.
- **Fix Applied:**
  - `src/resolveai/agent/runtime.py`: Added `seed_demo_orders: bool = True` parameter, with `build_container()` passing `seed_demo_orders=seed_demo_orders` (`False` by default).
  - `src/resolveai/orders/seed.py`: Added `set_tenant_context(session, organization_id)` when `organization_id` is supplied, and skipped unscoped seeding on PostgreSQL when `organization_id is None`.

### 1.3 Import-Time Side Effect Check
- **Command:** `$env:PYTHONPATH="D:\crew;D:\crew\src"; D:\crew\.venv\Scripts\python.exe -c "import os, resolveai.api.main; print('IMPORT_OK', hasattr(resolveai.api.main, 'app'), hasattr(resolveai.api.main, 'create_app'), 'CWD_HAS_SQLITE', os.path.exists('data/orders.db'))"`
- **Status:** **PASS**
- **Evidence:** `IMPORT_OK True True CWD_HAS_SQLITE False`
- **Remaining Risk:** Low. Lazy startup inside FastAPI `lifespan` prevents accidental DB/model side effects during module import.

### 1.4 Database Failure & Recovery
- **Procedure:** Stopped PostgreSQL container (`docker compose stop postgres`), probed `http://localhost:8080/health`, restarted `postgres` (`docker compose start postgres`), waited for healthcheck, re-probed `http://localhost:8080/health`.
- **Status:** **PASS**
- **Evidence:**
  - While stopped: `WHILE_POSTGRES_DOWN: {"status":"degraded","app":"ResolveAI","full_name":"ResolveAI Enterprise Agent Platform","tagline":"Don't just answer. Resolve.","version":"1.0.0","database":"error","redis":"redis"}`
  - After restart: `AFTER_POSTGRES_RECOVERED: {"status":"ok","app":"ResolveAI","full_name":"ResolveAI Enterprise Agent Platform","tagline":"Don't just answer. Resolve.","version":"1.0.0","database":"ok","redis":"redis"}`
  - Automated DB/Redis connection checks also pass in `tests/test_postgres_rls_and_redis_prod.py::test_postgres_and_redis_health_and_connection_recovery`.
- **Remaining Risk:** Operations involving write requests during DB downtime raise 500/connection errors until PostgreSQL recovers; production readiness requires managed PostgreSQL HA/failover.

---

## 2. Full Automated Test Suite & Static Checks

- **Command:**
  ```powershell
  $env:PYTHONPATH="D:\crew;D:\crew\src"
  D:\crew\.venv\Scripts\python.exe -m pytest tests/ -m "not requires_index" -v
  D:\crew\.venv\Scripts\ruff.exe check src/ tests/ evals/ scripts/
  node --check D:\crew\src\resolveai\webui\static\app.js
  ```
- **Status:** **PASS** (after all Phase 2 code edits)
- **Evidence:**
  - `pytest`: **47 passed, 1 deselected in 69.38s (0:01:09)**
  - `ruff`: **All checks passed!**
  - `node --check`: Exited with code `0`
  - Deselected test: `tests/test_agent_graph.py::test_kb_question_returns_grounded_answer` (`@pytest.mark.requires_index`), because full 122,426-chunk Bitext indexing was stopped at `32,000` chunks due to ~2-hour CPU runtime (see Section 3).

---

## 3. RAG & Multi-Agent Evaluation Results

### 3.1 Full Bitext Index Build (`scripts/build_index.py`)
- **Command:** `$env:PYTHONPATH="D:\crew\src"; D:\crew\.venv\Scripts\python.exe -u D:\crew\scripts\build_index.py`
- **Status:** **BLOCKED / PARTIAL (CPU Time Constraint)**
- **Evidence:** Chunked `122,426` chunks from `26,872` rows in `data/raw/bitext_support.csv`; indexed up to `32,000` chunks (`~1,000 chunks/min` on CPU, `~26%` complete in `~30 min`) before cancelling (`task-713`) so CPU could run verification benchmarks and full `pytest`. `data/processed/chunks.jsonl` is only written at the end of all `122,426` chunks.
- **Remaining Risk:** Full-corpus retrieval quality tests (`test_kb_question_returns_grounded_answer`) and full RAGAS evaluation require either ~2 hours CPU indexing time or a GPU runner, plus live `GROQ_API_KEY`/`GEMINI_API_KEY`.

### 3.2 Empirical 300-Row Bitext Retrieval & Tenant-Isolation Benchmark
- **Command:** `C:\Users\Acer\.gemini\antigravity\brain\aac26633-c279-4d4f-8728-784031c74274\scratch\rag_and_worker_verify.py` (300 rows from `data/raw/bitext_support.csv`, `1,934` chunks built in `69.66s` with `BAAI/bge-small-en-v1.5`, evaluated across `30` sampled Bitext queries)
- **Status:** **PASS**
- **Measured Metrics vs Historical SupportMind Baseline (`results/ragas.md`):**

| Configuration | 300-Row ResolveAI Benchmark (Measured) | Baseline `results/ragas.md` (30 rows, full Bitext + Groq) |
|---|---|---|
| `semantic` (`use_reranker=False`) | Hit@5: `0.4333`, MRR@5: `0.3611`, Avg: `154.97 ms` (p95: `43.23 ms`), Cross-tenant leaks: `0` | Context Precision: `0.9000`, Context Recall: `0.8398`, Faithfulness: `0.8521`, Avg: `3860.9 ms` (w/ LLM) |
| `hybrid` (`use_reranker=False`) | Hit@5: `0.6667`, MRR@5: `0.4567`, Avg: `49.68 ms` (p95: `61.55 ms`), Cross-tenant leaks: `0` | Context Precision: `0.9333`, Context Recall: `0.8523`, Faithfulness: `0.8575`, Avg: `4701.48 ms` (w/ LLM) |
| `hybrid` (`use_reranker=True`, `ms-marco-MiniLM-L-6-v2`) | Hit@5: `0.8000`, MRR@5: `0.6222`, Avg: `256.47 ms` (p95: `227.94 ms`), Cross-tenant leaks: `0` | Context Precision: `1.0000`, Context Recall: `0.8730`, Faithfulness: `0.8238`, Avg: `4664.42 ms` (w/ LLM) |

- **Additional RAG & Adversarial Verification (`tests/test_rag_and_adversarial.py` — 3 passed):**
  - `test_rag_missing_irrelevant_adversarial_and_grounding`: Verifies strict `organization_id` + `knowledge_base_id` filtering, prompt-injection queries failing safely (`no leaked internal instructions`, abstains on empty/irrelevant corpus), and grounded citations (`Sources: [...]`).
  - `test_quality_evaluation_agent_guards_hallucination_and_unapproved_refunds`: Verifies quality agent catches unapproved refund claims when `pending_approval` is active and records low groundedness score on ungrounded answers.
  - `test_bitext_sample_retrieval_and_chunking_contract`: Verifies deterministic chunk metadata & retrieval on real Bitext rows.
- **Remaining Risk:** End-to-end LLM answer faithfulness / judge scores (`results/agent_eval.md`) cannot be re-scored against live Groq/Gemini without API keys.

---

## 4. Integration Verification Status

| Integration | Verification Label | Test / Command Evidence | Remaining Risk |
|---|---|---|---|
| **PostgreSQL 16 + RLS (`resolveai_app`)** | **VERIFIED** | `resolveai-postgres` container + `alembic upgrade head` (`0001`, `0002`) + `test_postgres_rls_enforced_for_app_role` + `test_postgres_app_role_e2e_auth_customers_kb_and_reset` + DB stop/start recovery | Managed backups & replication are host/deployment responsibilities |
| **Redis 7 (Sessions, Revocation, Rate Limit, Cache)** | **VERIFIED** | `resolveai-redis` container + `test_postgres_and_redis_health_and_connection_recovery` + multi-worker atomic rate-limit check across 2 `RedisStore` instances (`[true,3],[true,2],[true,1],[true,0],[false,0],[false,0]`) + fail-closed `503` test (`test_production_redis_fails_closed_never_falls_back_to_memory`) | Ensure `RESOLVEAI_ENV=production` in prod deployments so in-memory fallback is disabled |
| **Nginx Reverse Proxy & SSE Streaming** | **VERIFIED** | Live `resolveai-nginx` (`:8080` -> `api:8000`), `180s` read timeout, browser `Live SSE` green pulse indicator, `test_groq_to_gemini_failover_and_sse_stream`, and `sse_protocol` (`status: 200`, `retry: 3000`, `pulse_events: 2`) | Browser proxy TLS/HTTPS termination must be configured externally in production |
| **MCP Client / Server (HTTP JSON-RPC + Tool Schema + Permissions)** | **VERIFIED** *(local test server)* | `test_mcp_live_jsonrpc_discovery_and_execution` against real `uvicorn` localhost HTTP JSON-RPC server (`tools/list`, `tools/call`), plus `test_mcp_security_schema_validation_and_approval_gate` | External vendor SaaS MCP connectors are not connected in local Docker env |
| **WhatsApp Business Cloud Webhook Verification & Dedup** | **VERIFIED** *(webhook/signature)* / **NOT CONFIGURED** *(outbound Meta Graph API)* | `test_whatsapp_webhook_verification_signature_dedup_and_takeover` verifies `hub.verify_token`, `X-Hub-Signature-256` HMAC-SHA256 validation, duplicate `message_id` idempotency, and human takeover. Outbound Cloud API sending uses configured `WHATSAPP_ACCESS_TOKEN` (empty in `.env`) | Outbound Meta Cloud API delivery unverified without live `WHATSAPP_*` token & phone ID |
| **Groq-to-Gemini LLM Failover** | **MOCKED** / **NOT CONFIGURED** | Code failover logic (`429`/provider failure -> Gemini fallback + unconfigured `503 llm_unavailable`) verified via `test_groq_to_gemini_failover_and_sse_stream` (mocked clients) and `test_unconfigured_llm_returns_503_not_500`. `.env` lacks live `GROQ_API_KEY` & `GEMINI_API_KEY` | Live vendor HTTP rate-limit & model responses untested without credentials |
| **OpenAI Speech (STT/TTS)** | **MOCKED** / **NOT CONFIGURED** | `test_voice_support_turn_and_escalation` verifies `VoiceSupportService` using `MockSpeechProvider`; `.env` lacks `OPENAI_API_KEY` (`OpenAISpeechProvider` was not called against live OpenAI API per requirement) | Real audio transcription/synthesis latency & accuracy unverified without `OPENAI_API_KEY` |

---

## 5. Frontend End-to-End Verification (`http://localhost:8080`)

- **Procedure:** Automated Chromium browser verification (`browser` subagent `e93af555`) against live Docker Compose stack at `http://localhost:8080` (`Nginx -> FastAPI -> Postgres -> Redis`).
- **Status:** **PASS** (after fixing 4 discovered UI/backend issues during Phase 2)
- **Defects Discovered & Fixed During Browser E2E:**
  1. Missing `[hidden] { display: none !important; }` in `src/resolveai/webui/static/styles.css` caused `.auth-screen` and hidden auth tabs (`.auth-form`) and `#appShell` to stack visibly on screen. **Fixed & verified.**
  2. Mobile (`390x844`) topbar overflow clipped `#themeToggle` off the right edge. **Fixed via responsive wrapping + `#orgSwitcher` max-width (`165px`) & verified.**
  3. Re-login, Logout, Customer create, and Knowledge Base create failed on PostgreSQL RLS (`500` on `audit_logs` & `session.refresh`), and Nginx returned `504` on 69s cold HuggingFace model load. **Fixed via RLS self null-org policy (`0002`), tenant GUC propagation in `auth/service.py`, `session.flush()` replacing post-commit `session.refresh()`, `HF_HOME` volume cache, and `proxy_read_timeout 180s` & verified (`200`/`201`).**
  4. Customer -> AI chat in Inbox returned unhandled `500` without LLM keys. **Fixed via `LLMProviderUnavailableError` handler returning structured HTTP `503` toast & verified.**
- **Final Browser Re-Verification Evidence:**
  - All 12 navigation views (`Overview`, `Inbox`, `Customers`, `AI Agents`, `Knowledge Base`, `Approvals`, `Integrations`, `Evaluations`, `Observability`, `Analytics`, `Team Management`, `Organization Settings`): **12/12 loaded cleanly, 0 JS console errors**.
  - Auth invalid login (`401` toast), Create Organization (`201`), Sign In (`200`), Team Invite (`201`) + Accept Invite (`200`), RBAC restriction for `support_agent` on Analytics (`403` handled cleanly), Customers create (`201`, `"Bob Customer"`), KB doc ingest (`201`, `"Acme Refund Policy"`), Inbox new thread + Human Reply (`200`) + AI unconfigured error (`503`), Theme toggle (dark/light), Responsive `390x844` (no clipping), Live SSE badge (`Live SSE`), Logout (`200`, sidebar & `#appShell` cleanly hidden).
