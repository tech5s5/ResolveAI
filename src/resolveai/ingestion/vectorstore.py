from __future__ import annotations

import logging
import os
from collections.abc import Iterable
from typing import TYPE_CHECKING

import chromadb

from resolveai.models import ChunkRecord

if TYPE_CHECKING:
    from sentence_transformers import SentenceTransformer

logger = logging.getLogger(__name__)

COLLECTION_NAME = "resolveai_kb"


class EmbeddingService:
    """Lazy-loading SentenceTransformer embedding service to keep cold boot fast."""

    def __init__(self, model_name: str, eager_load: bool = False):
        self.model_name = model_name
        self._model: SentenceTransformer | None = None
        if eager_load:
            self._load_model()

    def _load_model(self) -> "SentenceTransformer":
        if self._model is None:
            import torch
            from sentence_transformers import SentenceTransformer

            cpu_threads = min(8, os.cpu_count() or 4)
            try:
                torch.set_num_threads(cpu_threads)
            except Exception:
                pass
            logger.info("Loading embedding model %s", self.model_name)
            try:
                self._model = SentenceTransformer(self.model_name, local_files_only=True)
            except Exception:
                self._model = SentenceTransformer(self.model_name)
        return self._model

    @property
    def model(self) -> SentenceTransformer:
        return self._load_model()

    def embed_documents(self, texts: list[str], batch_size: int = 64) -> list[list[float]]:
        return self.model.encode(
            texts,
            batch_size=batch_size,
            normalize_embeddings=True,
            show_progress_bar=False,
        ).tolist()

    def embed_query(self, text: str) -> list[float]:
        return self.model.encode(text, normalize_embeddings=True, show_progress_bar=False).tolist()


class ChromaIndex:
    def __init__(self, persist_directory: str, collection_name: str = COLLECTION_NAME):
        self.collection_name = collection_name
        self.client = chromadb.PersistentClient(path=persist_directory)
        self.collection = self.client.get_or_create_collection(
            name=self.collection_name, metadata={"hnsw:space": "cosine"}
        )

    def get_existing_ids(self, page_size: int = 10000) -> set[str]:
        """Return all chunk IDs currently stored in the persistent Chroma collection."""
        total = self.collection.count()
        if total == 0:
            return set()
        existing: set[str] = set()
        for offset in range(0, total, page_size):
            batch = self.collection.get(limit=page_size, offset=offset, include=[])
            existing.update(batch.get("ids") or [])
        return existing

    def reset(self) -> None:
        try:
            self.client.delete_collection(self.collection_name)
        except Exception:
            logger.debug("Collection did not exist during reset", exc_info=True)
        self.collection = self.client.get_or_create_collection(
            name=self.collection_name, metadata={"hnsw:space": "cosine"}
        )

    def upsert_chunks(self, chunks: Iterable[ChunkRecord], embeddings: list[list[float]], batch_size: int = 256) -> None:
        chunk_list = list(chunks)
        for start in range(0, len(chunk_list), batch_size):
            batch = chunk_list[start : start + batch_size]
            batch_embeddings = embeddings[start : start + batch_size]
            self.collection.upsert(
                ids=[chunk.chunk_id for chunk in batch],
                documents=[chunk.text for chunk in batch],
                metadatas=[chunk.metadata for chunk in batch],
                embeddings=batch_embeddings,
            )

    def delete_by_document(self, document_id: str) -> None:
        try:
            self.collection.delete(where={"document_id": document_id})
        except Exception:
            logger.debug("No chunks deleted for document %s", document_id, exc_info=True)

    def query(self, query_embedding: list[float], top_k: int, where: dict | None = None) -> dict:
        kwargs: dict = {"query_embeddings": [query_embedding], "n_results": top_k}
        if where:
            kwargs["where"] = where
        return self.collection.query(**kwargs)
