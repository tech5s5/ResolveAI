from __future__ import annotations

from langchain_text_splitters import RecursiveCharacterTextSplitter

from resolveai.models import ChunkRecord


def build_combined_text(instruction: str, response: str) -> str:
    return f"Customer issue:\n{instruction.strip()}\n\nApproved support response:\n{response.strip()}"


def chunk_documents(
    rows: list[dict],
    chunk_size: int,
    chunk_overlap: int,
    organization_id: str | None = None,
    knowledge_base_id: str | None = None,
) -> list[ChunkRecord]:
    splitter = RecursiveCharacterTextSplitter(chunk_size=chunk_size, chunk_overlap=chunk_overlap)
    chunks: list[ChunkRecord] = []

    for row in rows:
        combined = build_combined_text(row["instruction"], row["response"])
        split_chunks = splitter.split_text(combined)
        for index, chunk_text in enumerate(split_chunks):
            prefix = f"org-{organization_id}-" if organization_id else ""
            chunk_id = f"{prefix}row-{row['row_id']}-chunk-{index}"
            metadata = {
                "row_id": row["row_id"],
                "chunk_index": index,
                "category": row["category"],
                "intent": row["intent"],
                "instruction": row["instruction"],
            }
            if organization_id:
                metadata["organization_id"] = organization_id
            if knowledge_base_id:
                metadata["knowledge_base_id"] = knowledge_base_id
            if row.get("document_id"):
                metadata["document_id"] = row["document_id"]

            chunks.append(
                ChunkRecord(
                    chunk_id=chunk_id,
                    row_id=row["row_id"],
                    source_instruction=row["instruction"],
                    source_response=row["response"],
                    category=row["category"],
                    intent=row["intent"],
                    text=chunk_text,
                    metadata=metadata,
                )
            )
    return chunks


def chunk_plain_document(
    text: str,
    *,
    document_id: str,
    title: str,
    category: str = "general",
    intent: str = "documentation",
    row_id: int = 0,
    chunk_size: int = 300,
    chunk_overlap: int = 50,
    organization_id: str | None = None,
    knowledge_base_id: str | None = None,
) -> list[ChunkRecord]:
    splitter = RecursiveCharacterTextSplitter(chunk_size=chunk_size, chunk_overlap=chunk_overlap)
    split_chunks = splitter.split_text(text.strip()) or [text.strip()]
    records: list[ChunkRecord] = []
    for index, chunk_text in enumerate(split_chunks):
        chunk_id = f"doc-{document_id}-chunk-{index}"
        metadata = {
            "row_id": row_id,
            "chunk_index": index,
            "category": category,
            "intent": intent,
            "instruction": title,
            "document_id": document_id,
        }
        if organization_id:
            metadata["organization_id"] = organization_id
        if knowledge_base_id:
            metadata["knowledge_base_id"] = knowledge_base_id
        records.append(
            ChunkRecord(
                chunk_id=chunk_id,
                row_id=row_id,
                source_instruction=title,
                source_response=text.strip(),
                category=category,
                intent=intent,
                text=chunk_text,
                metadata=metadata,
            )
        )
    return records
