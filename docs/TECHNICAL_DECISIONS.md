# Technical Decisions — ResolveAI

## TD-001: Preserve Hybrid RAG & Refactor Package Namespace Safely
- **Context**: Existing `supportmind` package has a well-tested hybrid retrieval pipeline (BGE-small + Chroma + BM25 + RRF + MiniLM cross-encoder) and deterministic HITL/idempotency tests.
- **Decision**: Introduce `resolveai` as the primary package under `src/resolveai/` while keeping thin compatibility re-exports or migrating tests cleanly so existing logic (hybrid RRF, hydration, dominant-intent filtering, placeholder sanitization, refund idempotency) is preserved and enhanced with tenant filtering.
- **Trade-off**: Slightly more migration care in Phase 1, zero loss of working RAG and HITL behavior.

## TD-002: Eliminate Import-Time Side Effects via App Container & Lifespan
- **Context**: `supportmind/api/main.py` instantiates `RetrievalService` and `AgentRuntime` at import time, blocking tests and health/schema inspection when models or indexes aren't present.
- **Decision**: Move runtime services into an explicit `AppContainer` initialized during FastAPI `lifespan` (with lazy/optional retrieval model loading and dependency injection overrides for tests).
- **Trade-off**: Negligible runtime overhead; massive improvement in testability, startup reliability, and memory control.

## TD-003: PostgreSQL Primary Store + SQLite Test Compatibility + Alembic Migrations
- **Context**: Production requires PostgreSQL with foreign keys, indexes, connection pooling, transactions, and Row-Level Security (RLS). Local unit tests and CI without a live Postgres daemon benefit from fast isolated DB execution.
- **Decision**: Design all SQLAlchemy 2.0 models cleanly for PostgreSQL (UUIDs/strings, JSONB-compatible JSON columns, explicit indexes, `server_default`, RLS SQL migrations in Alembic) while keeping SQLAlchemy dialect abstractions clean so unit tests can run on SQLite/in-memory *and* PostgreSQL integration/RLS tests run against PostgreSQL.
- **Note**: Important business state is never stored exclusively in Redis; Redis handles caching, rate limiting, token revocation blocklists, and short-lived pub/sub/queues.

## TD-004: Tenant-Isolated Knowledge Retrieval (Chroma Metadata + Tenant BM25)
- **Context**: Existing retrieval loads one global `chunks.jsonl` and one global Chroma collection (`supportmind_kb`).
- **Decision**: Scope all `KnowledgeBase` and `Document` records by `organization_id`. Filter ChromaDB queries by `where={"organization_id": org_id}` (and `knowledge_base_id`), and partition/filter BM25 indexes per tenant (`organization_id`) with lazy caching so one organization can never retrieve another organization's documents. Preserve the shared Bitext baseline as an optional seedable platform/org KB.

## TD-005: Auth Architecture — JWT Access + Rotating Refresh Tokens + Redis Session Store
- **Context**: Need secure stateless-friendly API auth with immediate revocation capability.
- **Decision**: Short-lived JWT access tokens (HS256/RS256 configurable via `JWT_SECRET_KEY`) paired with opaque/hashed rotating refresh tokens stored in PostgreSQL (`refresh_tokens` / `user_sessions`) and checked against Redis revocation/blocklist. Password hashing via `argon2-cffi`. Every API request resolves `(user, organization_id, role)` server-side from verified token + membership lookup — never trusting client-supplied `organization_id` without verifying membership.

## TD-006: Code-Enforced Approval Gate with Backend Re-Verification & Idempotency
- **Context**: Existing `refund_initiate` only checks LangGraph's `Command(resume=...)` payload, and `api/main.py` updates `Approval` before resuming without expiration or actor validation.
- **Decision**: Generalize `ApprovalRequest` for any sensitive action (refunds, order cancellations, MCP tool executions, account actions). Enforce `idempotency_key` uniqueness, check RBAC (`supervisor` / `org_admin` / `super_admin`), verify `status == "pending"` and `expires_at > now` inside a DB transaction (`SELECT ... FOR UPDATE` on Postgres), and require the execution layer to re-read and verify the `ApprovalRequest` row from the database before executing the side effect.

## TD-007: Frontend Architecture — Dependency-Free Modular Enterprise SPA
- **Context**: SupportMind intentionally avoids heavy Node frontend build pipelines by serving static assets from FastAPI, while ResolveAI needs a 12-section enterprise SaaS dashboard with light/dark themes, charts, tables, SSE live updates, and auth flows.
- **Decision**: Build a clean, modular ES-module frontend (`src/resolveai/webui/static/` using vanilla JS ES modules + SVG charts/data tables + semantic CSS variables for light & dark themes) served by FastAPI (and Nginx in Docker Compose). Zero build-step fragility, fast load, full visual control, and every control wired to real `/api/v1/...` endpoints.

## TD-008: Safe Multi-Agent Graph Without Unnecessary LLM Overhead
- **Context**: Prompt warns: *"Avoid unnecessary agent complexity. Use deterministic backend logic for simple tasks."*
- **Decision**: Implement the 6 specialized agents (`Supervisor`, `CustomerContext`, `Knowledge`, `Resolution`, `Escalation`, `QualityEvaluation`) inside LangGraph with a shared typed `ResolveGraphState`, persistent checkpointing, per-step `agent_executions` tracing, and deterministic fast paths (e.g., deterministic ID extraction, policy threshold checks, and citation/placeholder validators) alongside LLM reasoning so latency and token cost remain bounded.

## TD-009: MCP Tool Execution Sandbox & Strict Schema Validation
- **Context**: External business integrations via Model Context Protocol must never allow arbitrary shell commands or raw SQL.
- **Decision**: Implement an `MCPToolRegistry` and `MCPExecutionGateway` supporting declarative HTTP/JSON-RPC/stdio-allowlisted MCP connectors with strict JSON-schema parameter validation, encrypted per-org credentials, role & org-level tool allowlists, timeouts, retries, execution logs, and mandatory `ApprovalRequest` routing for tools marked `requires_approval=True`.
