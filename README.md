# ResolveAI — Enterprise Agentic Customer Support Platform

**Don't just answer. Resolve.**

ResolveAI (`resolveai-enterprise-agent-platform`) is a multi-tenant AI SaaS customer support platform that combines specialized LangGraph agents, tenant-isolated hybrid RAG (semantic + BM25 + cross-encoder reranking), persistent customer memory, Model Context Protocol (MCP) tool integrations, WhatsApp Business Cloud API support, voice support, OpenTelemetry observability, AI quality evaluations, and code-enforced human approval workflows.

## Key Capabilities

- **Multi-Tenant SaaS & RBAC**: Organization isolation with PostgreSQL Row-Level Security (RLS) policies, Argon2 password hashing, JWT access + rotating refresh tokens, Redis-backed session revocation & rate limiting, multi-org switching, and 4 roles (`super_admin`, `org_admin`, `supervisor`, `support_agent`).
- **Specialized Multi-Agent LangGraph Orchestration**:
  - `SupervisorAgent`, `CustomerContextAgent`, `KnowledgeAgent`, `ResolutionAgent`, `EscalationAgent`, `QualityEvaluationAgent`.
  - Durable `SqliteSaver` / DB checkpointing across process restarts (`tests/test_agent_restart_resume.py`).
  - Idempotent order/refund actions (`tests/test_orders_idempotency.py`).
- **Tenant-Isolated Hybrid RAG**: BGE-small semantic search + BM25 keyword retrieval + Reciprocal Rank Fusion + Cross-Encoder reranking + placeholder sanitization.
- **Persistent Customer Memory**: Short-term + long-term semantic customer memory with PII scrubbing, retention policies, and customer edit/delete controls.
- **MCP Tool Gateway & Human Approval Center**: JSON-schema validated tool execution, Fernet-encrypted credentials, mandatory approval workflows for sensitive actions, and explicit blocks against arbitrary shell/raw SQL execution.
- **Omnichannel Support**: Web Inbox, official WhatsApp Business Cloud API webhooks (with HMAC-SHA256 verification and deduplication), and provider-abstracted Voice Support (STT/TTS).
- **Observability & AI Evaluation**: OpenTelemetry distributed tracing with PII/secret scrubbing, real-data operational analytics, and an AI Evaluation Dashboard for prompt/model regression testing.
- **12-View Enterprise SaaS Dashboard**: Built-in light/dark responsive web UI served at `/`.

## Quick Start (Local Development)

```bash
python -m venv .venv --system-site-packages
.venv\Scripts\activate   # or: source .venv/bin/activate
pip install -r requirements.txt

cp .env.example .env
alembic upgrade head
PYTHONPATH=src python scripts/run_api.py
```

Open `http://localhost:8000` to create your organization or sign in.

## Running Tests

```bash
# Deterministic unit, security, multi-tenancy, approval, WhatsApp, voice & concurrency suite
PYTHONPATH=.;src pytest tests/ -m "not requires_index and not requires_postgres" -v

# Lint check
ruff check src/ tests/ evals/ scripts/
```

## Documentation

- [Architecture](docs/ARCHITECTURE.md)
- [API Reference](docs/API.md)
- [Deployment & Backup Guide](docs/DEPLOYMENT.md)
- [Security Architecture](docs/SECURITY.md)
- [Testing Guide](docs/TESTING.md)
- [Development Progress](docs/PROGRESS.md)
