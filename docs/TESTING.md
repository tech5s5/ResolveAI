# ResolveAI Testing Guide

## Test Categories

| File | Scope |
|---|---|
| `tests/test_auth_and_rbac.py` | Invalid login, expired JWT, refresh token rotation & replay revocation, RBAC violations, privilege escalation prevention, email verification, password reset |
| `tests/test_multitenancy_isolation.py` | Cross-tenant isolation for conversations, KB Chroma+BM25 retrieval, customer memories, MCP tool execution, and multi-org switching |
| `tests/test_approvals_and_mcp.py` | Approval rejection, duplicate decision (`409`), expired approval (`410`), MCP forbidden-tool block, JSON-schema validation (`422`), MCP approval gate |
| `tests/test_whatsapp_and_voice.py` | WhatsApp challenge verification, HMAC-SHA256 rejection (`403`), duplicate webhook deduplication, invalid payload (`400`), voice turns & escalation |
| `tests/test_memory_eval_obs_perf.py` | Real analytics, evaluation datasets/runs/human review, OTel span scrubbing, PostgreSQL RLS statement coverage, concurrent multi-tenant `/chat` |
| `tests/test_agent_graph.py` | LangGraph routing, missing order id ask flow, cancel, auto-refund, escalate, repeated OMS failure escalation |
| `tests/test_agent_restart_resume.py` | Durable LangGraph `interrupt()` + `SqliteSaver` checkpoint resume across separate runtime instances |
| `tests/test_agent_tools.py` | Order lookup, cancel eligibility, under-cap refund, escalation persistence |
| `tests/test_orders_idempotency.py` | Deterministic idempotency keys preventing double refunds |
| `tests/test_hybrid.py` | Reciprocal Rank Fusion ranking order |

## Running Tests

```bash
# Deterministic offline suite (no external API keys or built index required)
PYTHONPATH=.;src pytest tests/ -m "not requires_index and not requires_postgres" -v

# Linting
ruff check src/ tests/ evals/ scripts/
```
