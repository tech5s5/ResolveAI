# Existing Architecture — SupportMind

## 1. System Overview

SupportMind is a single-tenant Python monolith serving both a FastAPI REST API and a vanilla HTML/CSS/JS web UI from a single process (`scripts/run_api.py` -> `supportmind.api.main:app`).

```text
Browser (webui/static: index.html, app.js, styles.css)
   │
   ├── POST /query ──▶ SupportMindService (generation/__init__.py)
   │                      ├── RetrievalService (hybrid: Chroma + BM25 + RRF + CrossEncoder)
   │                      └── GroqGenerationService (Groq llama-3.1-8b-instant)
   │
   ├── POST /chat  ──▶ AgentRuntime (agent/runtime.py)
   │                      ├── LangGraph StateGraph (understand -> ask | act -> guard -> respond | escalate)
   │                      ├── SqliteSaver (data/checkpoints.db)
   │                      ├── LLMClient (Groq llama-3.3-70b-versatile -> Gemini fallback)
   │                      ├── RetrievalService (kb_search tool)
   │                      └── OrdersClient (SQLite data/orders.db)
   │
   └── GET/POST /approvals* ──▶ OrdersClient + LangGraph Command(resume=...)
```

---

## 2. Module Breakdown

### 2.1 Configuration (`src/supportmind/config.py`, `config/supportmind.yaml`)
- `SupportMindConfig` (Pydantic): `app`, `paths`, `models`, `chunking`, `retrieval`, `generation`, `evaluation`, `orders_seed`, `agent`.
- `EnvironmentSettings` (`pydantic-settings`, `.env`): `groq_api_key`, `groq_eval_api_key`, `gemini_api_key`, `supportmind_config_path`, `groq_base_url`.
- `load_config()` resolves relative paths against `Path.cwd()`.

### 2.2 Ingestion & Vector Store (`src/supportmind/ingestion/`)
- `loader.py`: `load_support_dataset(csv_path)` reads `bitext_support.csv`, drops null rows.
- `chunker.py`: `chunk_documents()` formats `"Customer issue:\n{instruction}\n\nApproved support response:\n{response}"` and splits via `RecursiveCharacterTextSplitter(chunk_size=300, chunk_overlap=50)` into `ChunkRecord`s (`row-{id}-chunk-{idx}`).
- `vectorstore.py`:
  - `EmbeddingService`: wraps `SentenceTransformer("BAAI/bge-small-en-v1.5")` with `normalize_embeddings=True`.
  - `ChromaIndex`: `chromadb.PersistentClient` with cosine collection `"supportmind_kb"`.
- `pipeline.py`: `build_vector_index()` runs full ingestion, writes ChromaDB vectors + `data/processed/chunks.jsonl`.

### 2.3 Hybrid Retrieval & Generation (`src/supportmind/retrieval/`, `src/supportmind/generation/`)
- `SemanticRetriever`: embeds query and queries `ChromaIndex`.
- `BM25Retriever`: tokenizes `ChunkRecord.text` with `\b\w+\b` and indexes with `BM25Okapi`.
- `reciprocal_rank_fusion`: fuses semantic + BM25 rankings using `1 / (rrf_k + rank)`.
- `CrossEncoderReranker`: scores `(query, chunk.text)` pairs with `cross-encoder/ms-marco-MiniLM-L-6-v2`.
- `RetrievalService`: orchestrates base retrieval, optional reranking, row hydration (reconstructing full instruction+response text and deduplicating by `row_id` and normalized signature), and `_filter_by_dominant_intent`.
- `SupportMindService`: orchestrates `RetrievalService` + `GroqGenerationService` with `TimerResult` latency breakdown (`retrieval_ms`, `rerank_ms`, `generation_ms`, `total_ms`) and `Citation` construction.

### 2.4 LangGraph Resolution Agent (`src/supportmind/agent/`)
- **State (`state.py`)**: `AgentState` TypedDict (`thread_id`, `messages` with `operator.add`, `intent`, `order_id`, `amount`, `reason`, `confidence`, `missing_field`, `order_snapshot`, `kb_chunks`, `tool_log`, `consecutive_failures`, `escalated`, `escalation_reason`, `final_response`).
- **Graph (`graph.py`)**:
  1. `understand_node`: calls `LLMClient.complete(..., json_mode=True)` with `UNDERSTAND_SYSTEM_PROMPT` to classify intent (`order_status`, `cancel_order`, `refund`, `kb_question`, `escalate`), `order_id`, `amount`, `reason`, `confidence`, `missing_field`.
  2. `route_after_understand`: `escalate` -> `escalate`; order-required intent without `order_id` -> `ask`; otherwise -> `act`.
  3. `ask_node`: asks for order number and returns `END`.
  4. `act_node`: bounded loop (`max_tool_iterations=4`) calling `kb_search`, `order_lookup`, `cancel_order`, or `refund_initiate`, tracking `consecutive_failures` (`max_consecutive_failures=2`).
  5. `guard_node` & `route_after_guard`: routes to `escalate` if `consecutive_failures >= max_consecutive_failures`, else `respond`.
  6. `escalate_node`: calls `escalate_to_human`, sets `escalated=True`.
  7. `respond_node`: synthesizes final answer (via LLM for `kb_question`, deterministic templates for order actions).
- **Runtime (`runtime.py`)**: `AgentRuntime` owns SQLite session factory, `seed_database`, `OrdersClient`, `RetrievalService`, `LLMClient`, `SqliteSaver` checkpointer via `ExitStack`, and compiled graph.

### 2.5 Mock Order System (`src/supportmind/orders/`)
- **Models (`models.py`)**: `Customer`, `Order`, `Refund` (unique `idempotency_key`), `Approval` (UUID PK, `thread_id`, `refund_id`, `order_id`, `amount`, `status`, `expires_at`, `decided_at`), `Escalation`.
- **Client (`client.py`)**: `OrdersClient` injects 10–50ms latency and `failure_rate` (`SimulatedOmsError`) on `lookup_order`, `cancel_order`, and `get_or_create_refund`.
- **Seed (`seed.py`)**: `seed_database()` generates 50 customers and 200 orders deterministically (`random_seed=7`).

### 2.6 Evaluation (`src/supportmind/evaluation/`, `evals/`)
- `evaluation/runner.py`: RAGAS metrics (`faithfulness`, `answer_relevancy`, `context_precision`, `context_recall`) using `llama-3.1-8b-instant` judge and `BAAI/bge-small-en-v1.5` embeddings.
- `evals/`: 30 scripted scenarios across 7 categories, `Gemini` simulated user, `Groq` 8b reply judge, and deterministic SQLite checks (`evals/runner.py::evaluate_result`).
