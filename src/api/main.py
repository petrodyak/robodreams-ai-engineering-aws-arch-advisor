"""The application: start-up, error handlers, routes (spec §3, §7).

- Start-up (`lifespan`) creates once: the tracer, the teams, the run slots, the model client (only
  when a model key is set: without one the service starts and `/v1/ask` is 503 `not_configured`,
  spec §12) and the search index. The index is built by a background task, so the process answers
  at once: `/healthz` and every `/v1/*` call are 503 `not_ready` until it is in memory.
- With demo mode on, the sandbox team's files are renamed to `.prev` at every start (D47), and a
  warning names every other key bound to that team: it shares the sandbox.
- Every response carries `X-Trace-Id`. The id is decided when the request arrives, so a refusal, a
  422 and a 500 have one too; a request that reaches the agent writes its trace line under it.
- Personal data (spec §10): the tracer is built with `redact`, and the lifespan wraps the log record
  factory with it at start-up and restores the old one at shut-down.
- Errors: an `ApiError` is its status and `{"error": {"code", "message", "trace_id"}}`, with
  `Retry-After` when set; FastAPI's own 422 body is kept; any other exception is a bug: logged with
  the trace id and answered 500 `internal`, without its text.
- A request whose `Host` header is not one of `ALLOWED_HOSTS` is answered 400 `invalid_host`
  (`middleware.py`).
- A request body larger than `max_body_bytes` (config/api.yaml) is answered 413
  `payload_too_large` before the key is checked and before anything is parsed (`middleware.py`).
- `uvicorn src.api.main:create_app --factory` calls `create_app()` with no settings: then `.env` is
  read (as the CLI does) and the settings come from the environment.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager

import redis.asyncio as aioredis
from dotenv import load_dotenv
from fastapi import APIRouter, Depends, FastAPI, Request
from fastapi.responses import JSONResponse
from redis.exceptions import RedisError

from src.agent.llm import ToolUseLLM
from src.agent.search_tool import build_agent_index
from src.agent.tracing import Tracer, make_langfuse
from src.api.alerts import alert_loop
from src.api.cache import bump_state, corpus_hash
from src.api.deps import require_ready, trace_id_of
from src.api.errors import ApiError
from src.api.guardrails import pii
from src.api.jobs import Jobs
from src.api.logs import install_redaction, log_requests_to_stdout
from src.api.middleware import (
    BodyLimitMiddleware,
    HostCheckMiddleware,
    TraceIdMiddleware,
    error_body,
)
from src.api.routes import approvals, ask, ops, reviews
from src.api.runs import Resources, RunSlots, Teams
from src.api.seed import rebuild_sandbox
from src.api.settings import Settings, load_settings
from src.rag.config import load_config

log = logging.getLogger("src.api")


async def api_error_handler(request: Request, error: ApiError) -> JSONResponse:
    headers = {}
    if error.retry_after is not None:
        headers["Retry_After"] = error.retry_after
    return error_body(
        error.status, error.code, error.message, trace_id_of(request), **headers
    )


async def _load_index(res: Resources) -> None:
    overlay = res.settings.overlay
    try:
        index = await asyncio.to_thread(
            build_agent_index, load_config(), overlay=overlay
        )
        res.corpus_hash = await asyncio.to_thread(corpus_hash, index)
        res.index = index
        log.info("the search index is ready: %d chunks", len(index.chunks))
    except Exception as error:
        res.index_error = f"{type(error).__name__}: {error}"
        log.exception("the search index did not load")


async def build_resources(settings: Settings, *, build_index: bool = True) -> Resources:
    if settings.sandbox_team:
        team = settings.sandbox_team
        renamed = rebuild_sandbox(team, settings.api.var_dir)
        if renamed:
            log.info("sandbox team %s: %d file(s) moved to .prev", team, len(renamed))
        for name in settings.keys.names:
            caller = settings.keys.by_name(name)
            if name != settings.demo_key_name and caller and caller.team == team:
                log.warning(
                    "the key %r is bound to the sandbox team %s: its state is rebuilt at every start",
                    name,
                    team,
                )
    cfg = settings.agent
    res = Resources(
        settings=settings,
        tracer=Tracer(
            cfg.traces_dir / "api.jsonl", langfuse=make_langfuse(), redact=pii.redact
        ),
        teams=Teams(settings),
        slots=RunSlots(settings.api.max_concurrent_runs, settings.api.run_wait_s),
        # no connection is made here: the first command connects (a Redis that is down at the
        # start only fails the requests, it does not stop the process)
        redis=aioredis.Redis.from_url(
            settings.redis_url, socket_connect_timeout=2, socket_timeout=2
        ),
        llm=(
            ToolUseLLM(cfg.model, cfg.effort, cfg.max_tokens_per_call)
            if settings.model_configured
            else None
        ),
    )
    res.jobs = Jobs(
        res.redis,
        ttl_s=settings.api.job_ttl_s,
        max_running=settings.api.max_concurrent_jobs,
    )
    if settings.sandbox_team:
        # the sandbox's rebuilt state: the answers cached over the old one stop matching (spec §8)
        try:
            await bump_state(res.redis, settings.sandbox_team)
        except RedisError as error:
            log.warning("the sandbox's cache state was not bumped: %s", error)
    if build_index:
        res.index_task = asyncio.create_task(_load_index(res))
    return res


async def _shut_down(res: Resources) -> None:
    for task in (res.alert_task,):
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    if res.jobs is not None:
        await res.jobs.close()
    task = res.index_task
    if task is not None and not task.done():
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    await res.teams.close()
    for client in (res.llm, res.redis):  # the model's HTTP and Redis connections
        close = getattr(client, "aclose", None)
        if close is not None:
            await close()


def create_app(
    settings: Settings | None = None,
    *,
    build: Callable[[Settings], Awaitable[Resources]] = build_resources,
) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # first: the lines of the start-up are redacted too; restored however the process ends
        restore_logging = install_redaction(pii.redact)
        stop_request_log = log_requests_to_stdout()  # one JSON line per request (§11)
        try:
            s = settings
            if s is None:
                load_dotenv()
                s = load_settings()
            res = await build(s)
            app.state.resources = res
            # the alert's evaluation every alert_every_s (spec §11)
            res.alert_task = asyncio.create_task(
                alert_loop(res.alert, s.api.alert_every_s)
            )
            try:
                if (
                    res.jobs is not None
                ):  # the tasks of the last process are gone (spec §9)
                    await res.jobs.fail_interrupted()
                yield
            finally:
                await _shut_down(res)
        finally:
            stop_request_log()
            restore_logging()

    app = FastAPI(
        title="aws-arch-advisor",
        summary="AWS architecture review against the Well-Architected Framework, with sources",
        version="4.0",
        lifespan=lifespan,
    )
    # the last one added is the outermost: the trace id is given first, so a 400 of the host
    # check and a 413 of the body limit have one too; the host is checked before a body is read
    app.add_middleware(BodyLimitMiddleware)
    app.add_middleware(HostCheckMiddleware)
    app.add_middleware(TraceIdMiddleware)
    app.add_exception_handler(ApiError, api_error_handler)
    v1 = APIRouter(prefix="/v1", dependencies=[Depends(require_ready)])
    v1.include_router(ask.router)
    v1.include_router(approvals.router)
    v1.include_router(reviews.router)
    app.include_router(v1)
    app.include_router(ops.router)
    return app
