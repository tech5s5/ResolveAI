from __future__ import annotations

import logging
import time
from itertools import islice

from resolveai.config import ResolveAIConfig
from resolveai.ingestion.chunker import chunk_documents
from resolveai.ingestion.loader import load_support_dataset
from resolveai.ingestion.vectorstore import ChromaIndex, EmbeddingService
from resolveai.utils.io import write_jsonl

logger = logging.getLogger(__name__)


def _batched(items: list, batch_size: int):
    iterator = iter(items)
    while batch := list(islice(iterator, batch_size)):
        yield batch


def build_vector_index(
    config: ResolveAIConfig,
    organization_id: str | None = None,
    *,
    resume: bool = True,
    force_rebuild: bool = False,
    batch_size: int = 256,
    encode_batch_size: int = 128,
) -> int:
    df = load_support_dataset(str(config.paths.raw_data))
    rows = [
        {
            "row_id": int(idx),
            "instruction": record["instruction"],
            "response": record["response"],
            "category": record["category"],
            "intent": record["intent"],
        }
        for idx, record in df.iterrows()
    ]

    chunks = chunk_documents(
        rows=rows,
        chunk_size=config.chunking.chunk_size,
        chunk_overlap=config.chunking.chunk_overlap,
        organization_id=organization_id,
    )
    logger.info("Generated %s chunks from %s records", len(chunks), len(rows))

    vector_index = ChromaIndex(str(config.paths.vectorstore_dir))
    if force_rebuild or not resume:
        vector_index.reset()
        existing_ids: set[str] = set()
    else:
        existing_ids = vector_index.get_existing_ids()

    pending_chunks = [chunk for chunk in chunks if chunk.chunk_id not in existing_ids]
    logger.info(
        "Index status: total=%s, already_indexed=%s, remaining=%s",
        len(chunks),
        len(chunks) - len(pending_chunks),
        len(pending_chunks),
    )

    if pending_chunks:
        embedding_service = EmbeddingService(config.models.embedding_model, eager_load=True)
        # Sort by text length to minimize padding overhead during Transformer forward passes
        pending_chunks.sort(key=lambda c: len(c.text))
        t_start = time.perf_counter()
        processed = 0
        for batch_number, chunk_batch in enumerate(_batched(pending_chunks, batch_size), start=1):
            embeddings = embedding_service.embed_documents(
                [chunk.text for chunk in chunk_batch],
                batch_size=encode_batch_size,
            )
            vector_index.upsert_chunks(chunk_batch, embeddings=embeddings, batch_size=batch_size)
            processed += len(chunk_batch)
            if batch_number % 10 == 0 or processed == len(pending_chunks):
                elapsed = max(0.001, time.perf_counter() - t_start)
                rate = processed / elapsed
                eta_min = ((len(pending_chunks) - processed) / rate) / 60 if rate > 0 else 0.0
                logger.info(
                    "Indexed %s/%s remaining (%s/%s total, %.1f chunks/s, ETA %.1f min)",
                    processed,
                    len(pending_chunks),
                    len(chunks) - len(pending_chunks) + processed,
                    len(chunks),
                    rate,
                    eta_min,
                )

    write_jsonl(config.paths.processed_chunks, [chunk.model_dump() for chunk in chunks])
    logger.info("Vector index and processed chunk manifest saved successfully (%s chunks)", len(chunks))
    return len(chunks)
