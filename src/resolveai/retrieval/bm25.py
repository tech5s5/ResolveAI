from __future__ import annotations

import re

from rank_bm25 import BM25Okapi

from resolveai.models import ChunkRecord, RetrievedChunk


def tokenize(text: str) -> list[str]:
    return re.findall(r"\b\w+\b", text.lower())


class BM25Retriever:
    """BM25 keyword retriever with strict optional tenant and KB isolation."""

    def __init__(self, chunks: list[ChunkRecord]):
        self.chunks = list(chunks)
        self._rebuild_index()

    def _rebuild_index(self) -> None:
        self.tokenized_corpus = [tokenize(chunk.text) for chunk in self.chunks]
        self.index = BM25Okapi(self.tokenized_corpus) if self.tokenized_corpus else None

    def add_chunks(self, new_chunks: list[ChunkRecord]) -> None:
        if not new_chunks:
            return
        existing_ids = {c.chunk_id for c in self.chunks}
        added = [c for c in new_chunks if c.chunk_id not in existing_ids]
        if added:
            self.chunks.extend(added)
            self._rebuild_index()

    def remove_document_chunks(self, document_id: str) -> None:
        before = len(self.chunks)
        self.chunks = [c for c in self.chunks if c.metadata.get("document_id") != document_id]
        if len(self.chunks) != before:
            self._rebuild_index()

    def search(
        self,
        query: str,
        top_k: int,
        organization_id: str | None = None,
        knowledge_base_id: str | None = None,
    ) -> list[RetrievedChunk]:
        if not self.chunks or self.index is None:
            return []

        scores = self.index.get_scores(tokenize(query))
        eligible_indices = []
        for idx, chunk in enumerate(self.chunks):
            if organization_id is not None and chunk.metadata.get("organization_id") != organization_id:
                continue
            if knowledge_base_id is not None and chunk.metadata.get("knowledge_base_id") != knowledge_base_id:
                continue
            eligible_indices.append(idx)

        ranked_indices = sorted(eligible_indices, key=lambda idx: scores[idx], reverse=True)[:top_k]
        results = []
        for idx in ranked_indices:
            chunk = self.chunks[idx]
            results.append(
                RetrievedChunk(
                    chunk_id=chunk.chunk_id,
                    text=chunk.text,
                    score=float(scores[idx]),
                    source="bm25",
                    metadata=chunk.metadata,
                )
            )
        return results
