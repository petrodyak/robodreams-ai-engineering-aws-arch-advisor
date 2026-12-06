"""`python -m src.api.warm`: build the agent's search index once and exit (spec §15).

The Dockerfile runs it at build time: it downloads the embedding and rerank models and embeds the
corpus into the disk cache, so the image starts with a warm index instead of paying minutes of CPU
at every start.
"""

import logging
import time

from src.agent.search_tool import build_agent_index
from src.rag.config import load_config


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    started = time.perf_counter()
    index = build_agent_index(load_config(), overlay=False)
    print(
        f"index warm: {len(index.chunks)} chunks in {time.perf_counter() - started:.0f} s"
    )


if __name__ == "__main__":
    main()
