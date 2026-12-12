# Implementation Roadmap — ResolveAI Enterprise Agent Platform

This roadmap structures the transformation of SupportMind into **ResolveAI** across controlled, testable phases.

---

## Phase 0: Repository Audit & Architecture Understanding (Complete)
- Extract `SupportMind-main.zip` and inspect all 88 archive entries.
- Document audit (`INITIAL_CODEBASE_AUDIT.md`), current architecture (`EXISTING_ARCHITECTURE.md`), technical decisions (`TECHNICAL_DECISIONS.md`), roadmap (`IMPLEMENTATION_ROADMAP.md`), and live tracker (`PROGRESS.md`).

## Phase 1: Rebranding & Architectural Foundation
- Complete rebrand from SupportMind to **ResolveAI** (`ResolveAI Enterprise Agent Platform`, tagline: *"Don't just answer. Resolve."*).
- Add compatibility package shims / migration path from `supportmind` to `resolveai` without breaking existing tests or scripts.
- Eliminate import-time side effects in FastAPI via lifespan/lazy dependency container so tests, migrations, and OpenAPI generation run cleanly without requiring pre-built indexes or live API keys.
- Unify LLM client usage (`LLMClient`) across RAG generation, agents, and evaluators, with structured logging, consistent error envelopes, versioned `/api/v1` routes (while preserving backward-compatible routes or clean transitions), `.env.example`, and CI workflow.
- Establish isolated `.venv` and verify baseline tests pass.

## Phase 2: PostgreSQL, Multi-Tenancy, & RBAC Authentication
- Production SQLAlchemy 2.0 models + Alembic migrations supporting PostgreSQL (with SQLite compatibility for zero-infra unit tests where needed, and PostgreSQL Row-Level Security + Docker Postgres for full integration).
- Full schema: `organizations`, `users`, `organization_memberships`, `roles`, `permissions`, `customers`, `conversations`, `messages`, `tickets`, `ai_agents`, `agent_executions`, `agent_checkpoints`, `customer_memories`, `knowledge_bases`, `documents`, `document_chunks`, `tool_integrations`, `approval_requests`, `audit_logs`, `usage_records`, `evaluation_datasets`, `evaluation_runs`, `evaluation_results`, `webhook_events`, `voice_sessions`, `orders`, `refunds`, `escalations`.
- Tenant isolation middleware & context propagation (`organization_id`), PostgreSQL RLS policies, tenant-scoped KB collections/filters, and organization usage quotas/settings.
- Authentication & RBAC: Argon2 password hashing, JWT access tokens + rotating refresh tokens, Redis-backed session/revocation & rate limiting (with in-memory/fakeredis fallback for local test mode), email verification tokens, password reset flow, organization switching, audit logging, and 4-role RBAC (`super_admin`, `org_admin`, `supervisor`, `support_agent`).

## Phase 3: Enterprise SaaS UI & Operational Dashboard
- Replace the 2-tab static demo UI with a full multi-page enterprise SaaS interface (light & dark themes, responsive sidebar + topbar with org switcher, auth screens: login, register org, accept invite, password reset).
- 12 dedicated views: Overview, Inbox, Customers, AI Agents, Knowledge Base, Approvals, Integrations, Evaluations, Observability, Analytics, Team Management, Organization Settings.
- Real backend analytics endpoints (active/total/resolved/escalated conversations, pending approvals, active agents, failed executions, avg latency, tokens, estimated cost, CSAT, trends) + search/filter/date range + Server-Sent Events (SSE) / WebSocket live updates.

## Phase 4: Long-Term Customer Memory & Multi-Agent LangGraph Architecture
- **Long-Term Customer Memory**: short-term thread memory, persistent structured `customer_memories` in PostgreSQL, semantic vector retrieval (tenant-isolated), summarization, retention/expiration policies, and customer CRUD/forget controls.
- **Specialized Multi-Agent LangGraph System**:
  1. `SupervisorAgent` (routing, coordination, budget/step tracking)
  2. `CustomerContextAgent` (memory + history + recurring issues)
  3. `KnowledgeAgent` (tenant-scoped hybrid RAG + reranking + placeholder-safe grounded citations)
  4. `ResolutionAgent` (approved tools, order/MCP actions, idempotency)
  5. `EscalationAgent` (frustration/policy/failure detection, ticket/escalation creation)
  6. `QualityEvaluationAgent` (grounding, citation, policy compliance check before final send)
- Persistent execution checkpoints, `agent_executions` tracing, retry & max-iteration caps.

## Phase 5: MCP Integrations & Human Approval Center
- **MCP Client Layer**: MCP tool discovery, JSON-schema validation, org-scoped encrypted credentials (`cryptography` Fernet), tool permission policies, execution timeouts, retries, execution logs, and mandatory approval gates for sensitive tools (no arbitrary shell or raw SQL).
- **Human Approval Center**: Generalized approval workflow for refunds, cancellations, account actions, and sensitive MCP tool calls. Backend validation, idempotency keys, payload preview, expiration sweeper, approve/reject with reason & actor audit trail, and backend re-verification before execution.

## Phase 6: WhatsApp Business Platform Integration
- Provider-abstracted messaging gateway (`MessagingProvider` interface + `WhatsAppCloudProvider`).
- Organization-level WhatsApp config & encrypted secrets.
- `GET` webhook verification challenge, `POST` HMAC-SHA256 `X-Hub-Signature-256` verification, duplicate webhook event deduplication (`webhook_events`), incoming message -> customer identification -> conversation mapping -> agent execution -> outgoing reply / template messages, status tracking (`sent`, `delivered`, `read`, `failed`), human takeover pause/resume, and usage tracking.

## Phase 7: OpenTelemetry & AI Evaluation Dashboard
- OpenTelemetry instrumentation (`TracerProvider`, `MeterProvider`, OTLP exporter, FastAPI/SQLAlchemy/agent/retrieval/LLM/MCP spans & metrics) with PII/secret scrubbing processor.
- Persistent observability metrics API feeding the Observability UI.
- AI Evaluation Engine: evaluation datasets, repeatable runs, prompt/model version comparison, deterministic + reference-based + model-assisted scoring (answer correctness, retrieval relevance, groundedness, hallucination indicators, citation correctness, tool selection accuracy, task completion, escalation correctness, policy compliance), regression diffing, and human review workflow.

## Phase 8: Voice Support
- Provider-abstracted Speech-to-Text (STT) & Text-to-Speech (TTS) service (`SpeechProvider` interface with configurable local/cloud adapters and safe offline/test fallback).
- Voice session lifecycle (`voice_sessions` table), audio upload / WebSocket streaming endpoint, transcription -> existing ResolveAI multi-agent pipeline (preserving tenant isolation, memory, and human approval gates) -> TTS response audio + transcript storage + human escalation.

## Phase 9: Comprehensive Testing, Optimization, & Deployment
- Full test suite covering Auth, Multi-tenancy (cross-tenant isolation across DB, KB, memory, tools), AI Agents (tool errors, missing context, timeouts, loop guards), Approvals (unauthorized, expired, duplicate, concurrent), WhatsApp (signatures, duplicates, failures), Database transactions/migrations, and Performance/concurrency.
- Production Dockerfiles, `docker-compose.yml` (API, PostgreSQL + pgvector/postgres, Redis, Nginx reverse proxy, OTel collector optional profile), Alembic entrypoint, health checks, GitHub Actions CI/CD, and complete docs (`ARCHITECTURE.md`, `API.md`, `DEPLOYMENT.md`, `SECURITY.md`, `TESTING.md`).
