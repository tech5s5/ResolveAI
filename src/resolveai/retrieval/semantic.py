from __future__ import annotations

from resolveai.ingestion.vectorstore import ChromaIndex, EmbeddingService
from resolveai.models import RetrievedChunk


class SemanticRetriever:
    def __init__(self, embedding_service: EmbeddingService, vector_index: ChromaIndex):
        self.embedding_service = embedding_service
        self.vector_index = vector_index

    @staticmethod
    def _build_where(organization_id: str | None, knowledge_base_id: str | None) -> dict | None:
        clauses = []
        if organization_id is not None:
            clauses.append({"organization_id": organization_id})
        if knowledge_base_id is not None:
            clauses.append({"knowledge_base_id": knowledge_base_id})
        if not clauses:
            return None
        if len(clauses) == 1:
            return clauses[0]
        return {"$and": clauses}

    def search(
        self,
        query: str,
        top_k: int,
        organization_id: str | None = None,
        knowledge_base_id: str | None = None,
    ) -> list[RetrievedChunk]:
        count = self.vector_index.collection.count()
        if count == 0:
            return []
        query_embedding = self.embedding_service.embed_query(query)
        where = self._build_where(organization_id, knowledge_base_id)
        result = self.vector_index.query(
            query_embedding=query_embedding,
            top_k=min(top_k, count),
            where=where,
        )
        documents = (result.get("documents") or [[]])[0]
        metadatas = (result.get("metadatas") or [[]])[0]
        distances = (result.get("distances") or [[]])[0]
        ids = (result.get("ids") or [[]])[0]

        return [
            RetrievedChunk(
                chunk_id=chunk_id,
                text=text,
                score=1.0 - float(distance),
                source="semantic",
                metadata=metadata or {},
            )
            for chunk_id, text, metadata, distance in zip(ids, documents, metadatas, distances, strict=False)
        ]
