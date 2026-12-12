# Initial Codebase Audit — SupportMind to ResolveAI

## 1. Repository Inventory & Extraction

Source archive: `SupportMind-main.zip` (88 entries total, including directories).

Top-level layout after extraction:
- `config/supportmind.yaml` — YAML configuration for paths, models, chunking, retrieval, generation, evaluation, orders seeding, and agent limits.
- `data/raw/bitext_support.csv` — Public Bitext customer support benchmark dataset (`flags, instruction, category, intent, response`).
- `evals/` — 30-scenario scripted agent evaluation suite (`scenarios.py`, `simulated_user.py`, `judge.py`, `runner.py`).
- `results/` — Pre-generated evaluation reports (`ragas.md`, `agent_eval.md`).
- `scripts/` — CLI utilities (`build_index.py`, `seed_orders.py`, `run_api.py`, `run_evaluation.py`, `run_agent_evals.py`).
- `src/supportmind/` — Core application package (`agent/`, `api/`, `evaluation/`, `generation/`, `ingestion/`, `llm/`, `orders/`, `retrieval/`, `utils/`, `webui/`).
- `tests/` — Pytest suite (`conftest.py`, `test_agent_graph.py`, `test_agent_restart_resume.py`, `test_agent_tools.py`, `test_hybrid.py`, `test_orders_idempotency.py`).
- `Dockerfile`, `render.yaml`, `pytest.ini`, `requirements.txt`, `README.md`.

Note: `README.md` references `.env.example` and `.github/workflows/ci.yml`, neither of which is present in `SupportMind-main.zip`.

---

## 2. Valuable Existing Functionality to Preserve

1. **Hybrid Retrieval & Reranking Pipeline (`src/supportmind/retrieval/`, `src/supportmind/ingestion/`)**:
   - `SemanticRetriever` (`BAAI/bge-small-en-v1.5` + ChromaDB cosine collection) combined with `BM25Retriever` (`rank_bm25.BM25Okapi`) via `reciprocal_rank_fusion` (`rrf_k=60`).
   - `CrossEncoderReranker` (`cross-encoder/ms-marco-MiniLM-L-6-v2`) with `_hydrate_row_results` (deduplication by `row_id` and normalized response signature; drops non-positive rerank scores) and `_filter_by_dominant_intent`.
   - `RetrievalService` contract (`retrieve(query, mode, use_reranker, top_k)` returning `(final_results, traces, rerank_ms)`).
2. **Placeholder Sanitization (`src/supportmind/generation/__init__.py`)**:
   - `sanitize_placeholders`, `chunk_placeholder_density`, `should_use_placeholder_fallback`, and `build_fallback_answer` safely handle Bitext `{{Placeholder}}` tokens so raw template tags are not leaked to end users.
3. **Durable Human-in-the-Loop Approval Gate & Refund Idempotency (`src/supportmind/agent/tools.py`, `src/supportmind/orders/client.py`)**:
   - `refund_idempotency_key` (`sha256(thread_id:order_id:amount)[:32]`) backed by `UniqueConstraint("idempotency_key", name="uq_refund_idempotency_key")` on `Refund`.
   - `get_or_create_approval` is idempotent on `refund_id` to handle LangGraph node replay on `Command(resume=...)`.
   - `langgraph.types.interrupt(...)` enforces `refund_approval_cap` in Python code rather than relying solely on LLM prompt compliance.
4. **LLM Failover & Eval Quota Isolation (`src/supportmind/llm/client.py`, `src/supportmind/config.py`)**:
   - `LLMClient` wraps Groq (`llama-3.3-70b-versatile`) with `tenacity` retries and automatic Gemini (`gemini-flash-lite-latest`) fallback, recording `FailoverEvent` records.
   - `EnvironmentSettings.for_eval()` isolates evaluation traffic onto `GROQ_EVAL_API_KEY`.
5. **Evaluation Harnesses (`src/supportmind/evaluation/`, `evals/`)**:
   - RAGAS evaluation across 3 retrieval modes (`semantic`, `hybrid`, `hybrid + rerank`).
   - 30-scenario scripted agent evaluation with deterministic SQLite state assertions and independent LLM reply judging.
6. **Existing Deterministic Tests (`tests/`)**:
   - `test_agent_restart_resume.py` proves `SqliteSaver` checkpoint durability across process/connection boundaries.
   - `test_orders_idempotency.py` proves duplicate refund prevention.

---

## 3. Broken, Incomplete, Experimental, or Duplicated Implementations

1. **Eager Import-Time Initialization in `src/supportmind/api/main.py`**:
   - `_config`, `_settings`, `_retrieval_service`, `service`, and `agent_runtime` are instantiated at module import time.
   - Importing `supportmind.api.main` crashes immediately if `data/processed/chunks.jsonl` has not been built or if `GROQ_API_KEY` is unset, breaking unit tests, OpenAPI introspection, and graceful startup.
2. **Duplicated LLM Client Logic**:
   - `GroqGenerationService` (`src/supportmind/generation/__init__.py`) instantiates its own `Groq(...)` client instead of using `LLMClient`, bypassing Gemini fallback and failover event tracking.
   - `evals/judge.py` also constructs a raw `Groq` client directly.
3. **Inconsistent RAG Generation Between `/query` and `/chat`**:
   - `/query` (`GroqGenerationService`) slices `select_generation_chunks(chunks)` to `chunks[:1]`, runs placeholder fallback checks, and sanitizes `{{...}}` tags.
   - `/chat` (`respond_node` in `src/supportmind/agent/graph.py`) passes `chunks[:2]` to `KB_RESPOND_SYSTEM_PROMPT` without placeholder sanitization or `should_use_placeholder_fallback` — contributing to scenario `s27` failing in `results/agent_eval.md`.
4. **Multi-Turn Context Loss in `understand_node` (`src/supportmind/agent/graph.py`)**:
   - Every invocation of `understand_node` resets `order_snapshot: None, kb_chunks: [], tool_log: [], escalated: False, escalation_reason: None`. Follow-up turns lose prior retrieved order snapshots and tool history.
5. **Refund Eligibility & Approval State Gaps**:
   - `OrdersClient.get_or_create_refund` does not verify whether an order is in a refundable status (e.g., an already `cancelled` or `refunded` order can still get a `Refund` row created).
   - `decide_approval` in `src/supportmind/api/main.py` mutates the DB approval row *before* resuming the LangGraph graph, without checking expiration (`expires_at`) at decision time and without transactional consistency if `graph.invoke(Command(resume=...))` raises.
   - `refund_initiate` trusts the LangGraph `Command(resume=...)` payload (`decision.get("decision") == "approved"`) without re-verifying the `Approval` record in the database.
6. **File-Based `LLMCache` (`src/supportmind/llm/cache.py`)**:
   - Loads the entire JSON file into memory and rewrites the whole file on every `set()`. Not process/thread-safe, unbounded in size, and unsuitable for multi-tenant production.
7. **Heavy Startup Memory Footprint**:
   - `RetrievalService.__init__` eagerly loads `BAAI/bge-small-en-v1.5`, `cross-encoder/ms-marco-MiniLM-L-6-v2`, and 122k+ chunks in memory, documented as causing OOM (>512MB RAM) on Render free tier.
8. **Missing Repo Artifacts**:
   - `.env.example` and `.github/workflows/ci.yml` are documented in `README.md` but absent from the extracted archive.

---

## 4. Security Vulnerabilities & Architectural Limitations

| Area | Current Gap / Risk | Severity |
|---|---|---|
| **Authentication & RBAC** | Zero authentication on `/query`, `/chat`, `/approvals`, `/approvals/{id}`, and `/`. Anyone can read or approve/reject refunds. | Critical |
| **Multi-Tenancy** | No `organization_id` anywhere. All customers, orders, refunds, approvals, escalations, vector embeddings, BM25 indexes, and LangGraph checkpoints live in shared global stores. | Critical |
| **Database Layer** | SQLite (`orders.db`, `checkpoints.db`) with `create_all()`, no migrations (Alembic), no connection pooling, no row-level security, ephemeral filesystem risk. | High |
| **Thread Hijacking** | `POST /chat` accepts arbitrary `thread_id` with no ownership or tenant check. | High |
| **Approval Security** | No approver identity, no role check (Supervisor/Org Admin), no reason tracking, no DB verification inside `refund_initiate` after resume, no optimistic lock / concurrency guard against double decision. | High |
| **Error Exposure** | `HTTPException(status_code=500, detail=str(exc))` leaks internal exception details to clients. | Medium |
| **Rate Limiting & Caching** | No API rate limiting; no Redis backing; `LLMCache` is unencrypted local JSON. | Medium |
| **Audit & Observability** | No audit log table, no distributed tracing (OpenTelemetry), no token/cost/latency metrics persistence. | Medium |
| **Frontend & UX** | Only 2 tabs (`Ask`, `Resolve`), no auth screens, no tenant switcher, no analytics, no inbox/customer/agent/KB/team/settings management. | High |
