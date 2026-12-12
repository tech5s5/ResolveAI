# ResolveAI Architecture

## High-Level System Topology

```text
Clients (Enterprise Web UI / WhatsApp Cloud Webhook / Voice Client / REST API)
                                │
                                ▼
               Nginx Reverse Proxy (deploy/nginx.conf)
                                │
                                ▼
         FastAPI Application (src/resolveai/api/main.py)
   ├── Auth & RBAC Middleware (JWT + Redis JTI Blocklist + Rate Limiter)
   ├── Multi-Tenant Context & PostgreSQL RLS (app.current_organization_id)
   ├── OpenTelemetry Tracer + PIIScrubbingSpanProcessor
   │
   ├── MultiAgentOrchestrator (src/resolveai/agent/multi_agent.py)
   │      ├── CustomerContextAgent (CustomerMemoryService)
   │      ├── LangGraph StateGraph (Supervisor -> Knowledge | Resolution | Escalation)
   │      │      ├── KnowledgeAgent (Tenant-scoped Hybrid RAG: Chroma + BM25 + RRF + Reranker)
   │      │      └── ResolutionAgent (OrdersClient + MCPGateway + HITL interrupt())
   │      └── QualityEvaluationAgent (Groundedness, Placeholder & Policy Guard)
   │
   ├── Human Approval Center (DB-verified approval_requests + Idempotency Keys)
   ├── WhatsAppService (HMAC-SHA256 + WebhookEvent deduplication)
   ├── VoiceSupportService (SpeechProvider STT/TTS abstraction)
   └── EnterpriseEvaluationService (Datasets, Runs, Version Diff, Human Review)
                                │
          ┌─────────────────────┼─────────────────────┐
          ▼                     ▼                     ▼
     PostgreSQL 16           Redis 7              ChromaDB
 (Durable State + RLS)  (Rate Limit / Revoke) (Tenant Vector Index)
```

## Package Layout

- `src/resolveai/config.py` — Typed YAML + environment settings (`ResolveAIConfig`, `EnvironmentSettings`).
- `src/resolveai/db/` — 25+ SQLAlchemy 2.0 models, PostgreSQL RLS policies, session factory, RBAC seeder, and Redis wrapper.
- `src/resolveai/auth/` — Argon2 hashing, JWT access tokens, rotating refresh sessions, organization switching, RBAC dependencies.
- `src/resolveai/agent/` — LangGraph graph, tools, prompts, runtime, and 6-agent `MultiAgentOrchestrator`.
- `src/resolveai/ingestion/` & `src/resolveai/retrieval/` & `src/resolveai/generation/` — Hybrid RAG stack with tenant metadata and BM25 isolation.
- `src/resolveai/memory/` — Long-term customer memory with PII scrubbing, semantic ranking, and retention expiration.
- `src/resolveai/mcp/` — MCP client gateway with JSON-schema validation, encrypted auth secrets, and approval gating.
- `src/resolveai/channels/` — Messaging provider abstraction and WhatsApp Cloud API integration.
- `src/resolveai/observability/` — OpenTelemetry tracer & PII/secret scrubbing span processor.
- `src/resolveai/evaluation/` — RAGAS evaluation + enterprise dataset/run evaluation engine.
- `src/resolveai/voice/` — STT/TTS provider abstraction and voice session service.
- `src/resolveai/webui/static/` — 12-view enterprise SaaS web console (`index.html`, `styles.css`, `app.js`).
- `src/supportmind/` — Backward-compatibility re-export shims for legacy scripts/tests.
