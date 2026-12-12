from __future__ import annotations

import argparse

from resolveai.config import load_config
from resolveai.ingestion.pipeline import build_vector_index
from resolveai.logging_config import configure_logging


def main() -> None:
    parser = argparse.ArgumentParser(description="Build or resume the ResolveAI Bitext vector index.")
    parser.add_argument("--rebuild", action="store_true", help="Reset existing Chroma collection and rebuild from scratch.")
    parser.add_argument("--batch-size", type=int, default=256, help="Upsert batch size (default: 256).")
    parser.add_argument("--encode-batch-size", type=int, default=128, help="Encoder forward-pass batch size (default: 128).")
    args = parser.parse_args()

    config = load_config()
    configure_logging(config.app.log_level)
    build_vector_index(
        config,
        resume=not args.rebuild,
        force_rebuild=args.rebuild,
        batch_size=args.batch_size,
        encode_batch_size=args.encode_batch_size,
    )


if __name__ == "__main__":
    main()
