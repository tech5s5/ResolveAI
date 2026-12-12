from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from resolveai.models import RetrievedChunk

if TYPE_CHECKING:
    from sentence_transformers import CrossEncoder

logger = logging.getLogger(__name__)


class CrossEncoderReranker:
    """Lazy-loading cross-encoder reranker to avoid heavy startup RAM spikes."""

    def __init__(self, model_name: str, eager_load: bool = False):
        self.model_name = model_name
        self._model: CrossEncoder | None = None
        if eager_load:
            self._load_model()

    def _load_model(self) -> "CrossEncoder":
        if self._model is None:
            from sentence_transformers import CrossEncoder

            logger.info("Loading reranker model %s", self.model_name)
            self._model = CrossEncoder(self.model_name)
        return self._model

    @property
    def model(self) -> CrossEncoder:
        return self._load_model()

    def rerank(self, query: str, chunks: list[RetrievedChunk], top_k: int) -> list[RetrievedChunk]:
        if not chunks:
            return []
        pairs = [(query, chunk.text) for chunk in chunks]
        scores = self.model.predict(pairs)
        reranked = sorted(zip(chunks, scores, strict=False), key=lambda item: float(item[1]), reverse=True)[:top_k]
        return [
            RetrievedChunk(
                chunk_id=chunk.chunk_id,
                text=chunk.text,
                score=float(score),
                source="rerank",
                metadata=chunk.metadata,
            )
            for chunk, score in reranked
        ]
