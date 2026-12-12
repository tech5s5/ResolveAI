# ResolveAI Security Architecture

## 1. Multi-Tenant Isolation
- Every tenant-owned record carries `organization_id`.
- API endpoints derive `organization_id` exclusively from verified JWT claims + active `organization_memberships` lookup (`get_current_auth`). Client-supplied organization IDs are never trusted without membership verification.
- On PostgreSQL, `alembic/versions/0001_initial_resolveai.py` and `src/resolveai/db/rls.py` enable and force Row-Level Security (`ENABLE ROW LEVEL SECURITY` / `FORCE ROW LEVEL SECURITY`) across 23 tenant-scoped tables using transaction-local `app.current_organization_id`.
- Hybrid retrieval scopes ChromaDB queries via `where={"organization_id": organization_id}` and filters BM25 candidates by `organization_id`.

## 2. Authentication & RBAC
- Passwords hashed with Argon2id (`argon2-cffi`).
- Short-lived JWT access tokens with unique `jti` checked against Redis revocation blocklist.
- Refresh tokens stored as SHA-256 hashes in `user_sessions` and rotated on every refresh; reuse of a revoked refresh token triggers replay detection and revokes all active sessions for that user.
- Roles: `super_admin`, `org_admin`, `supervisor`, `support_agent`. Invitations and role updates block non-super-admins from assigning `super_admin`.

## 3. Human Approval & Tool Execution Safety
- Sensitive actions (refunds above `refund_approval_cap`, flagged MCP tools) pause execution and create an `Approval` record with an `idempotency_key` and `expires_at`.
- Decisions require `approval:decide` permission (`supervisor`, `org_admin`, `super_admin`).
- Execution layers (`refund_initiate`, `MCPGateway.execute_tool`) re-verify `Approval.status == "approved"` directly in the database — never trusting LLM text or unverified resume payloads.
- `MCPGateway` explicitly forbids arbitrary shell/command or raw SQL tool names (`FORBIDDEN_TOOL_NAMES`) and validates tool inputs against JSON Schema.

## 4. Webhook, Secret, & Telemetry Protection
- Organization integration and WhatsApp secrets are encrypted at rest with Fernet (`cryptography`).
- WhatsApp webhooks verify `X-Hub-Signature-256` using constant-time HMAC-SHA256 comparison and deduplicate via `uq_webhook_provider_event`.
- `SecretScrubbingFilter` (logs), `scrub_sensitive_memory` (customer memory), and `PIIScrubbingSpanProcessor` (OpenTelemetry) redact tokens, passwords, cards, SSNs, and email addresses.
