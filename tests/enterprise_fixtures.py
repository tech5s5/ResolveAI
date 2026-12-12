from __future__ import annotations

import hashlib
import math
from typing import Any

from fastapi.testclient import TestClient

from resolveai.api.main import build_container, create_app
from resolveai.config import EnvironmentSettings, load_config
from resolveai.db.redis_store import RedisStore
from resolveai.db.session import build_db_session_factory
from resolveai.models import RetrievedChunk
from resolveai.retrieval.pipeline import RetrievalService


class DeterministicFakeEmbeddingService:
    """Fast deterministic 64-dim bag-of-words embedding for offline unit/integration tests."""

    def __init__(self, dim: int = 64):
        self.dim = dim
        self._model = self  # signal to CustomerMemoryService that embeddings are available

    def _embed(self, text: str) -> list[float]:
        vec = [0.0] * self.dim
        for tok in text.lower().split():
            idx = int(hashlib.sha256(tok.encode("utf-8")).hexdigest(), 16) % self.dim
            vec[idx] += 1.0
        norm = math.sqrt(sum(x * x for x in vec)) or 1.0
        return [x / norm for x in vec]

    def embed_documents(self, texts: list[str], batch_size: int = 64) -> list[list[float]]:
        return [self._embed(t) for t in texts]

    def embed_query(self, text: str) -> list[float]:
        return self._embed(text)


class DeterministicFakeReranker:
    def rerank(self, query: str, chunks: list[RetrievedChunk], top_k: int) -> list[RetrievedChunk]:
        q_words = set(query.lower().split())
        scored = []
        for c in chunks:
            overlap = len(q_words & set(c.text.lower().split()))
            scored.append(
                RetrievedChunk(
                    chunk_id=c.chunk_id,
                    text=c.text,
                    score=float(overlap + 1),
                    source="rerank",
                    metadata=c.metadata,
                )
            )
        scored.sort(key=lambda x: x.score, reverse=True)
        return scored[:top_k]


class QueueLLMClient:
    def __init__(self, responses: list[str] | None = None):
        self._queue = list(responses or [])
        self.call_history: list[Any] = []
        self.failover_events: list[Any] = []

    def queue(self, *responses: str) -> None:
        self._queue.extend(responses)

    def complete(self, system_prompt: str, user_prompt: str, *, json_mode: bool = False, use_cache: bool = True, model: str | None = None) -> str:
        if not self._queue:
            return '{"intent": "kb_question", "order_id": null, "amount": null, "reason": "general question", "confidence": 0.9, "missing_field": null}' if json_mode else "Grounded answer.\n\nSources: [doc-1]"
        return self._queue.pop(0)


def build_test_app(tmp_path, *, llm_responses: list[str] | None = None):
    base_cfg = load_config()
    cfg = base_cfg.model_copy(
        update={
            "paths": base_cfg.paths.model_copy(
                update={
                    "orders_db": tmp_path / "resolveai.db",
                    "checkpoints_db": tmp_path / "checkpoints.db",
                    "vectorstore_dir": tmp_path / "chroma",
                    "processed_chunks": tmp_path / "missing_chunks.jsonl",
                    "llm_cache": tmp_path / "llm_cache.json",
                }
            ),
            "orders_seed": base_cfg.orders_seed.model_copy(update={"failure_injection_rate": 0.0}),
            "security": base_cfg.security.model_copy(update={"rate_limit_per_minute": 500, "auth_rate_limit_per_minute": 100}),
        }
    )
    settings = EnvironmentSettings(
        database_url=f"sqlite:///{tmp_path / 'resolveai.db'}",
        jwt_secret_key="test-jwt-secret-key-at-least-32-bytes-long",
        encryption_key="test-encryption-key-material-32bytes",
        otel_enabled=True,
        resolveai_env="development",
    )
    sf = build_db_session_factory(settings.database_url, create_tables=True)
    ret_svc = RetrievalService(cfg, require_manifest=False, eager_load_models=False)
    fake_embed = DeterministicFakeEmbeddingService()
    ret_svc.embedding_service = fake_embed
    ret_svc.semantic.embedding_service = fake_embed
    ret_svc.reranker = DeterministicFakeReranker()

    llm = QueueLLMClient(llm_responses)
    redis_store = RedisStore(None)
    container = build_container(
        config=cfg,
        settings=settings,
        session_factory=sf,
        redis_store=redis_store,
        llm_client=llm,
        retrieval_service=ret_svc,
        seed_demo_orders=False,
    )
    app = create_app(config=cfg, settings=settings, container=container)
    client = TestClient(app)
    return client, container, llm


def register_org(client: TestClient, org_name: str, email: str, password: str = "StrongPass123!") -> dict:
    resp = client.post(
        "/api/v1/auth/register",
        json={
            "organization_name": org_name,
            "full_name": f"{org_name} Admin",
            "email": email,
            "password": password,
        },
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


def auth_headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}
