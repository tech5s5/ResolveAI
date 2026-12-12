# ResolveAI — Known Limitations & Residual Risks

Last Updated: 2026-12-11 (Post Phase 2 Verification)

---

## 1. Unconfigured External Vendor Credentials (Environment Blockers)
The local workspace `.env` contains no vendor API keys (`GROQ_API_KEY`, `GEMINI_API_KEY`, `OPENAI_API_KEY`, `WHATSAPP_ACCESS_TOKEN`, `WHATSAPP_APP_SECRET`). Consequently:
- **Live Groq -> Gemini Failover:** Verified against mocked SDK adapters (`test_groq_to_gemini_failover_and_sse_stream`) and confirmed to fail cleanly with HTTP `503` (`code="llm_unavailable"`) when keys are absent, **not** against live Groq/Gemini production endpoints.
- **OpenAI Speech (`OpenAISpeechProvider`):** Verified end-to-end voice pipeline logic via `MockSpeechProvider` (`test_voice_support_turn_and_escalation`); live Whisper STT and OpenAI TTS calls were not run without `OPENAI_API_KEY`.
- **Meta WhatsApp Cloud Outbound Delivery:** Webhook challenge verification, HMAC-SHA256 validation, and duplicate webhook suppression are verified locally, whereas live outbound Meta Graph API message delivery requires tenant credentials.

## 2. Full 122k-Chunk Bitext Indexing Time on CPU
- Indexing all `26,872` Bitext rows (`122,426` chunks) via `scripts/build_index.py` runs at `~1,000 chunks/min` on CPU (`32,000` chunks observed in `~30 min`), requiring `~2 hours` on CPU to complete and write `data/processed/chunks.jsonl`.
- Because indexing was stopped at `32,000` chunks during Phase 2, `tests/test_agent_graph.py::test_kb_question_returns_grounded_answer` (`@pytest.mark.requires_index`) was deselected in the final pytest run, and retrieval metrics were benchmarked on an isolated `300`-row (`1,934`-chunk) Bitext index instead of all `122,426` chunks.
- First-time container cold-start embedding (`BAAI/bge-small-en-v1.5`) takes `>60s` while downloading weights from HuggingFace (`docker-compose.yml` now mounts `HF_HOME=/app/data/hf_cache` on the `resolveai_data` volume and Nginx `proxy_read_timeout` is `180s` to handle first load).

## 3. Architectural Scaling Considerations for Multi-Instance Production
- **LangGraph Checkpointer (`checkpoints.db`) & ChromaDB Persistence:** `AgentRuntime` currently uses local `SqliteSaver` (`config.paths.checkpoints_db`) and local persistent ChromaDB (`config.paths.vectorstore_dir`). This works cleanly for single-replica Docker deployment with a mounted `resolveai_data` volume, but horizontal multi-replica API scaling would require switching to `langgraph-checkpoint-postgres` and a networked vector DB / shared pgvector store.
- **Local Deployment Security Settings:** `docker-compose.yml` uses `.env` defaults (`RESOLVEAI_ENV=development` per `.env.example`). Production deployments must override `RESOLVEAI_ENV=production` (enforcing fail-closed Redis), generate high-entropy `JWT_SECRET_KEY` and `ENCRYPTION_KEY`, change database passwords (`resolveai_dev` / `resolveai_app_pass`), and place Nginx behind HTTPS/TLS termination.
- **CORS & WebUI Token Storage:** The WebUI stores JWT access/refresh tokens in `localStorage` for SPA convenience and connects SSE via `?token=` query parameter (`EventSource` cannot send custom `Authorization` headers). Production hardenings could replace this with `HttpOnly; Secure; SameSite=Strict` cookies if CSRF protection is added.
