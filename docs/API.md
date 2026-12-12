# ResolveAI REST API Reference

Base prefix: `/api/v1` (OpenAPI interactive docs available at `/docs` and `/openapi.json`).

## Health
- `GET /health` & `GET /api/v1/health` — Database, Redis, and service status.

## Authentication & Multi-Tenancy (`/api/v1/auth`)
- `POST /api/v1/auth/register` — Register new organization + initial `org_admin`, default KB, and 6 AI agents.
- `POST /api/v1/auth/login` — Authenticate with email/password, returns JWT access + refresh tokens.
- `POST /api/v1/auth/refresh` — Rotate refresh token (replay-protected).
- `POST /api/v1/auth/logout` — Revoke current JWT JTI in Redis and session in PostgreSQL.
- `POST /api/v1/auth/switch-organization` — Switch active tenant and issue scoped token.
- `POST /api/v1/auth/verify-email` — Confirm email verification token.
- `POST /api/v1/auth/password-reset/request` & `/confirm` — Password reset flow.
- `GET /api/v1/auth/me` — Current user, active org, role, permissions, memberships.

## Organizations & Team (`/api/v1/organizations`)
- `GET /api/v1/organizations`, `POST /api/v1/organizations`
- `GET /api/v1/organizations/current`, `PATCH /api/v1/organizations/current`
- `GET /api/v1/organizations/current/members`
- `POST /api/v1/organizations/current/invitations`, `POST /api/v1/organizations/invitations/accept`
- `PATCH /api/v1/organizations/current/members/{user_id}`, `DELETE /api/v1/organizations/current/members/{user_id}`
- `GET /api/v1/organizations/current/audit-logs`

## AI Copilot, Multi-Agent Chat, & Inbox (`/api/v1`)
- `POST /api/v1/query` — Tenant-scoped hybrid RAG query with citations and latency breakdown.
- `POST /api/v1/chat` — Multi-agent LangGraph resolution turn (`thread_id`, `pending_approval`, `agents_invoked`, `quality_score`).
- `GET /api/v1/conversations`, `POST /api/v1/conversations`, `GET /api/v1/conversations/{id}`, `PATCH /api/v1/conversations/{id}`, `POST /api/v1/conversations/{id}/messages`
- `GET /api/v1/tickets`
- `GET /api/v1/events/stream` — Server-Sent Events (SSE) live dashboard updates.

## Customers & Long-Term Memory (`/api/v1/customers`)
- `GET /api/v1/customers`, `POST /api/v1/customers`, `GET /api/v1/customers/{id}`
- `POST /api/v1/customers/{id}/memories`, `PATCH /api/v1/customers/{id}/memories/{memory_id}`, `DELETE /api/v1/customers/{id}/memories/{memory_id}`

## AI Agents & Knowledge Bases (`/api/v1`)
- `GET /api/v1/agents`, `PATCH /api/v1/agents/{agent_id}`, `GET /api/v1/agents/executions`
- `GET /api/v1/knowledge-bases`, `POST /api/v1/knowledge-bases`
- `GET /api/v1/knowledge-bases/documents`, `POST /api/v1/knowledge-bases/documents`, `DELETE /api/v1/knowledge-bases/documents/{document_id}`

## Human Approval Center & MCP Integrations (`/api/v1`)
- `GET /api/v1/approvals?status=...`, `POST /api/v1/approvals/{approval_id}`
- `GET /api/v1/integrations`, `POST /api/v1/integrations`, `POST /api/v1/integrations/{id}/discover`, `POST /api/v1/integrations/{id}/execute`, `GET /api/v1/integrations/logs`

## WhatsApp, Evaluations, Observability, Analytics & Voice (`/api/v1`)
- `GET /api/v1/webhooks/whatsapp/{organization_id}`, `POST /api/v1/webhooks/whatsapp/{organization_id}`, `GET /api/v1/whatsapp/events`
- `GET /api/v1/evaluations/datasets`, `POST /api/v1/evaluations/datasets`, `GET /api/v1/evaluations/runs`, `POST /api/v1/evaluations/runs`, `GET /api/v1/evaluations/runs/{run_id}/results`, `PATCH /api/v1/evaluations/results/{result_id}`
- `GET /api/v1/analytics/overview`, `GET /api/v1/observability/summary`
- `GET /api/v1/voice/sessions`, `POST /api/v1/voice/turn`
