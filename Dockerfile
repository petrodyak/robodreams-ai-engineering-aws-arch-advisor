# The HW 4 service image (spec §15). Layers, from the most stable to the least:
# the Python and uv → the locked dependencies → the code and the data the service reads →
# the warm index (models downloaded and the corpus embedded at build time, not at every start).
FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:0.12.7 /uv /uvx /bin/

# bytecode at install time; no uv cache (it would stay in the layer, unused); copy, not hard
# links; the image's own Python, never a downloaded one
ENV UV_COMPILE_BYTECODE=1 \
    UV_NO_CACHE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=0 \
    PYTHONUNBUFFERED=1

# the service runs as an ordinary user, never as root
RUN useradd --create-home --uid 1000 app \
    && mkdir -p /app/var \
    && chown -R app:app /app
WORKDIR /app
USER app

# dependencies only: this layer is rebuilt when uv.lock changes, not when the code does
COPY --chown=app:app pyproject.toml uv.lock .python-version ./
RUN uv sync --locked --no-dev --no-install-project

# the code and what it reads at run time (the corpus chunks, the overlay and editions, the quota
# tables of the MCP server, the architectures, the memory seeds)
COPY --chown=app:app src/ src/
COPY --chown=app:app config/ config/
COPY --chown=app:app prompts/ prompts/
COPY --chown=app:app architectures/ architectures/
COPY --chown=app:app data/rag/chunks.jsonl data/rag/chunks.jsonl
COPY --chown=app:app data/agent/ data/agent/
COPY --chown=app:app data/gold/ data/gold/
COPY --chown=app:app data/api/ data/api/

# the warm index: downloads the embedding and rerank models (~150 MB) and embeds 2,869 chunks
# into .cache/, owned by the service's user; minutes of CPU, paid once per build
RUN .venv/bin/python -m src.api.warm

ENV PATH="/app/.venv/bin:$PATH"
EXPOSE 8000
# After SIGTERM uvicorn waits for open connections before it runs the application's shutdown, by
# default with no limit. 110 s is over the longest question: run_wait_s (5) for a slot,
# ask_max_seconds (90), and a tool call that began just before the time ran out (tool_timeout_s,
# 10). compose.yaml gives the container 130 s before the kill, so the shutdown runs (patch 40.2).
CMD ["uvicorn", "src.api.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000", "--timeout-graceful-shutdown", "110", "--no-proxy-headers"]
